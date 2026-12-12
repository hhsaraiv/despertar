"""Wake-on-LAN, verificação de "está ligado?" e busca de aparelhos na rede local.

Este módulo não depende de GTK, para poder ser testado sozinho.
Tudo aqui é bloqueante: a interface chama estas funções em threads.
"""

import errno
import fcntl
import ipaddress
import re
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from gettext import gettext as _

# --- MAC -------------------------------------------------------------------

_MAC_ALLOWED = re.compile(r'^[0-9A-Fa-f:\-. ]+$')


def normalize_mac(text):
    """Aceita '02-00-5E-10-00-01', '0200.5e10.0001', '02005e100001'...
    Devolve '02:00:5e:10:00:01' ou None se não for um MAC válido."""
    text = (text or '').strip()
    if not text or not _MAC_ALLOWED.match(text):
        return None
    digits = re.sub(r'[^0-9A-Fa-f]', '', text)
    if len(digits) != 12:
        return None
    mac = ':'.join(digits[i:i + 2] for i in range(0, 12, 2)).lower()
    if mac in ('00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'):
        return None
    return mac


def is_randomized_mac(mac):
    """MAC "privado"/aleatório (bit de administração local ligado).
    Comum em Wi-Fi de celulares e notebooks; pode mudar e não serve para WoL."""
    mac = normalize_mac(mac)
    return bool(mac) and bool(int(mac[1], 16) & 0x2)


def valid_ipv4(text):
    try:
        ipaddress.IPv4Address((text or '').strip())
        return True
    except ValueError:
        return False


# --- Interfaces locais -------------------------------------------------------

SIOCGIFFLAGS = 0x8913
SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B
IFF_UP = 0x1
IFF_LOOPBACK = 0x8
IFF_POINTOPOINT = 0x10

MAX_SCAN_PREFIX = 22  # no máximo /22 (1022 endereços) por rede


@dataclass
class LocalNetwork:
    iface: str
    interface: ipaddress.IPv4Interface

    @property
    def address(self):
        return str(self.interface.ip)

    @property
    def network(self):
        return self.interface.network

    @property
    def scannable(self):
        net = self.network
        return net.is_private and MAX_SCAN_PREFIX <= net.prefixlen <= 30


def local_networks():
    """Redes IPv4 das interfaces ativas (sem loopback nem VPN ponto a ponto)."""
    result = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _index, name in socket.if_nameindex():
            req = struct.pack('256s', name.encode()[:15])
            try:
                flags = struct.unpack('H', fcntl.ioctl(s, SIOCGIFFLAGS, req)[16:18])[0]
                addr = socket.inet_ntoa(fcntl.ioctl(s, SIOCGIFADDR, req)[20:24])
                mask = socket.inet_ntoa(fcntl.ioctl(s, SIOCGIFNETMASK, req)[20:24])
            except OSError:
                continue  # interface sem IPv4
            if not flags & IFF_UP or flags & (IFF_LOOPBACK | IFF_POINTOPOINT):
                continue
            iface = ipaddress.IPv4Interface(f'{addr}/{mask}')
            if iface.network.prefixlen >= 31:
                continue
            result.append(LocalNetwork(name, iface))
    return result


def default_gateways():
    gateways = set()
    try:
        with open('/proc/net/route') as f:
            next(f)
            for line in f:
                fields = line.split()
                if len(fields) >= 4 and fields[1] == '00000000' and int(fields[3], 16) & 0x2:
                    gateways.add(socket.inet_ntoa(struct.pack('<L', int(fields[2], 16))))
    except OSError:
        pass
    return gateways


def read_arp_table():
    """{ip: (mac, interface)} das entradas completas da tabela ARP do sistema."""
    entries = {}
    try:
        with open('/proc/net/arp') as f:
            next(f)
            for line in f:
                fields = line.split()
                if len(fields) < 6:
                    continue
                ip, _hw, flags, mac, _mask, dev = fields[:6]
                mac = normalize_mac(mac)
                if mac and int(flags, 16) & 0x2:
                    entries[ip] = (mac, dev)
    except OSError:
        pass
    return entries


# --- Wake-on-LAN -------------------------------------------------------------

def magic_packet(mac):
    mac = normalize_mac(mac)
    if not mac:
        raise ValueError(_('Invalid MAC address'))
    return b'\xff' * 6 + bytes.fromhex(mac.replace(':', '')) * 16


def wake_targets(ip='', broadcast=''):
    """Para onde mandar o pacote: broadcast escolhido, broadcast da rede do IP
    (ou de todas as redes locais) e por fim 255.255.255.255."""
    targets = []
    if broadcast:
        targets.append(broadcast.strip())
    nets = local_networks()
    if ip:
        addr = ipaddress.IPv4Address(ip.strip())
        matched = [n for n in nets if addr in n.network]
        targets += [str(n.network.broadcast_address) for n in matched]
        if not matched:
            targets.append(str(addr))  # outra sub-rede: tenta direto
    else:
        targets += [str(n.network.broadcast_address) for n in nets]
    targets.append('255.255.255.255')
    return list(dict.fromkeys(targets))


def wake(mac, ip='', broadcast='', port=9, repeat=3):
    """Envia o magic packet. Devolve a lista de destinos que aceitaram o envio."""
    packet = magic_packet(mac)
    sent, errors = [], []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in wake_targets(ip, broadcast):
            try:
                for _ in range(repeat):
                    s.sendto(packet, (target, int(port)))
                sent.append(target)
            except OSError as e:
                errors.append(f'{target}: {e.strerror or e}')
    if not sent:
        raise OSError('; '.join(errors) or _('no destination available'))
    return sent


# --- Está ligado? --------------------------------------------------------------

PROBE_PORTS = (22, 80, 443, 445, 139, 3389, 5900, 8080, 9090)


def ping_many(hosts, timeout=1.0, attempts=1):
    """Ping ICMP sem root (socket "ping" do Linux).
    Devolve o conjunto de IPs que responderam, ou None se o sistema não permitir."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except OSError:
        return None
    alive = set()
    pending = list(dict.fromkeys(hosts))

    def drain():
        while True:
            try:
                data, addr = s.recvfrom(2048)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                continue
            if data and data[0] == 0:  # echo reply
                alive.add(addr[0])

    with s:
        s.setblocking(False)
        for _ in range(attempts):
            pending = [h for h in pending if h not in alive]
            if not pending:
                break
            for seq, host in enumerate(pending):
                packet = struct.pack('!BBHHH', 8, 0, 0, 0, seq & 0xFFFF) + b'despertar'
                for _try in range(2):
                    try:
                        s.sendto(packet, (host, 0))
                        break
                    except BlockingIOError:
                        select.select([], [s], [], 0.05)
                    except OSError:
                        break
                if seq % 32 == 31:
                    drain()
                    time.sleep(0.005)
            deadline = time.monotonic() + timeout
            while len(alive) < len(pending):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if select.select([s], [], [], remaining)[0]:
                    drain()
    return alive


def tcp_probe(ip, timeout=1.0, ports=PROBE_PORTS):
    """Tenta conectar em portas comuns. Conexão aceita OU recusada = máquina ligada
    (serve para computadores que bloqueiam ping, como o Windows)."""
    socks = []
    try:
        for port in ports:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setblocking(False)
            socks.append(s)
            err = s.connect_ex((ip, port))
            if err in (0, errno.ECONNREFUSED):
                return True
        deadline = time.monotonic() + timeout
        waiting = list(socks)
        while waiting:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _, writable, _ = select.select([], waiting, [], remaining)
            for s in writable:
                err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err in (0, errno.ECONNREFUSED):
                    return True
                waiting.remove(s)
        return False
    finally:
        for s in socks:
            s.close()


def is_up(ip, timeout=1.0):
    alive = ping_many([ip], timeout=timeout)
    if alive and ip in alive:
        return True
    return tcp_probe(ip, timeout=timeout)


# --- Procurar na rede ------------------------------------------------------------

class ScanError(Exception):
    pass


@dataclass
class Host:
    ip: str
    mac: str
    iface: str
    hostname: str = ''
    is_gateway: bool = False
    answered_ping: bool = True

    @property
    def randomized_mac(self):
        return is_randomized_mac(self.mac)


@dataclass
class ScanResult:
    networks: list
    hosts: list = field(default_factory=list)


def _resolve_names(ips, timeout=3.0):
    names = {}

    def worker(ip):
        try:
            name = socket.gethostbyaddr(ip)[0]
        except OSError:
            return
        if name and name != ip and not name.startswith('_'):
            names[ip] = name

    threads = [threading.Thread(target=worker, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return dict(names)


def _udp_poke(hosts):
    """Sem ping ICMP: manda um UDP vazio para forçar o sistema a resolver o ARP."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setblocking(False)
        for host in hosts:
            try:
                s.sendto(b'', (host, 9))
            except OSError:
                pass


def scan(timeout=1.5):
    """Descobre os aparelhos ligados nas redes locais, como a lista de clientes
    do roteador: IP, MAC e nome (quando o roteador/DNS informa)."""
    nets = list({n.network: n for n in reversed(local_networks()) if n.scannable}.values())[::-1]
    if not nets:
        raise ScanError(_('No local IPv4 network found to search.'))
    local_ips = {n.address for n in local_networks()}
    targets = list(dict.fromkeys(
        str(h) for n in nets for h in n.network.hosts() if str(h) not in local_ips))

    alive = ping_many(targets, timeout=timeout, attempts=2)
    if alive is None:
        _udp_poke(targets)
        time.sleep(timeout)

    gateways = default_gateways()
    hosts = []
    for ip, (mac, dev) in read_arp_table().items():
        addr = ipaddress.IPv4Address(ip)
        if ip in local_ips or not any(addr in n.network for n in nets):
            continue
        hosts.append(Host(ip=ip, mac=mac, iface=dev, is_gateway=ip in gateways,
                          answered_ping=alive is None or ip in alive))

    names = _resolve_names([h.ip for h in hosts])
    for h in hosts:
        h.hostname = names.get(h.ip, '')
    hosts.sort(key=lambda h: (not h.answered_ping, ipaddress.IPv4Address(h.ip)))
    return ScanResult(networks=nets, hosts=hosts)


if __name__ == '__main__':
    # Teste rápido pela linha de comando: python3 -m despertar.network
    result = scan()
    for n in result.networks:
        print(f'rede {n.network} via {n.iface}')
    for h in result.hosts:
        flags = ' '.join(x for x in (
            'roteador' if h.is_gateway else '',
            'mac-aleatorio' if h.randomized_mac else '',
            '' if h.answered_ping else 'sem-ping') if x)
        print(f'{h.ip:15} {h.mac} {h.iface:8} {h.hostname or "-"} {flags}')
