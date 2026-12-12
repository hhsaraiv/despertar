"""Despertar — liga computadores pela rede (Wake-on-LAN)."""

import json
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, fields

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import network  # noqa: E402

APP_ID = 'io.github.hhsaraiv.Despertar'
VERSION = '1.0.0'
WAKE_TIMEOUT = 120    # segundos esperando o computador responder
POLL_INTERVAL = 2     # segundos entre verificações enquanto liga
STATUS_INTERVAL = 20  # segundos entre verificações de status em segundo plano


def run_async(func, *args, on_done=None):
    """Roda func(*args) numa thread e chama on_done(resultado, erro) na thread da interface."""
    def worker():
        try:
            result, error = func(*args), None
        except Exception as e:  # noqa: BLE001 — mostrado ao usuário
            result, error = None, e
        if on_done:
            GLib.idle_add(lambda: on_done(result, error) and False)

    threading.Thread(target=worker, daemon=True).start()


# --- Dados ---------------------------------------------------------------------

@dataclass
class Device:
    name: str
    mac: str
    ip: str = ''
    broadcast: str = ''
    port: int = 9
    id: str = field(default_factory=GLib.uuid_string_random)


class DeviceStore:
    def __init__(self):
        self.path = os.path.join(GLib.get_user_config_dir(), 'despertar', 'devices.json')
        self.devices = []
        self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            print(f'despertar: não foi possível ler {self.path}: {e}', file=sys.stderr)
            return
        known = {f.name for f in fields(Device)}
        for item in data.get('devices', []):
            try:
                self.devices.append(Device(**{k: v for k, v in item.items() if k in known}))
            except TypeError:
                pass

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'version': 1, 'devices': [asdict(d) for d in self.devices]}, f, indent=2)
        os.replace(tmp, self.path)

    def find_by_mac(self, mac):
        return next((d for d in self.devices if d.mac == mac), None)

    def upsert(self, device):
        for i, d in enumerate(self.devices):
            if d.id == device.id:
                self.devices[i] = device
                break
        else:
            self.devices.append(device)
        self.save()

    def remove(self, device):
        self.devices = [d for d in self.devices if d.id != device.id]
        self.save()


# --- Linha de computador na tela principal -----------------------------------

class DeviceRow(Adw.ActionRow):
    def __init__(self, window, device):
        super().__init__(activatable=True, use_markup=False)
        self.window = window
        self.device = device
        self.online = None      # None = desconhecido
        self.waking = False
        self.checking = False
        self.wake_started = 0.0

        self.status_icon = Gtk.Image(icon_name='computer-symbolic', pixel_size=24)
        self.add_prefix(self.status_icon)

        self.spinner = Adw.Spinner(visible=False)
        self.add_suffix(self.spinner)

        self.wake_button = Gtk.Button(label='Ligar', valign=Gtk.Align.CENTER,
                                      css_classes=['suggested-action'])
        self.wake_button.connect('clicked', lambda *_: window.wake(self))
        self.add_suffix(self.wake_button)
        self.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))

        self.connect('activated', lambda *_: window.open_editor(device=self.device))
        self.refresh()

    def refresh(self, detail=None):
        d = self.device
        self.set_title(d.name)
        if detail:
            state = detail
        elif self.online is True:
            state = 'Ligado'
        elif self.online is False:
            state = 'Desligado'
        else:
            state = None
        parts = [p for p in (state, d.ip, d.mac) if p]
        self.set_subtitle(' · '.join(parts))

        for css in ('success', 'dim-label'):
            self.status_icon.remove_css_class(css)
        if self.online:
            self.status_icon.add_css_class('success')
            self.status_icon.set_tooltip_text('Ligado')
        else:
            self.status_icon.add_css_class('dim-label')
            self.status_icon.set_tooltip_text('Desligado' if self.online is False else None)

        self.spinner.set_visible(self.waking)
        self.wake_button.set_visible(not self.waking and not self.online)


# --- Diálogo adicionar/editar ------------------------------------------------

class DeviceDialog(Adw.Dialog):
    def __init__(self, window, device=None, prefill=None):
        super().__init__(title='Editar computador' if device else 'Adicionar computador',
                         content_width=440)
        self.window = window
        self.device = device
        src = device or prefill or Device(name='', mac='')

        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        cancel = Gtk.Button(label='Cancelar')
        cancel.connect('clicked', lambda *_: self.close())
        header.pack_start(cancel)
        self.save_button = Gtk.Button(label='Salvar', css_classes=['suggested-action'])
        self.save_button.connect('clicked', self._on_save)
        header.pack_end(self.save_button)

        page = Adw.PreferencesPage()

        main = Adw.PreferencesGroup(
            description='O IP é opcional, mas sem ele não dá para saber quando o computador ligou.')
        self.name_row = Adw.EntryRow(title='Nome', text=src.name)
        self.mac_row = Adw.EntryRow(title='Endereço MAC', text=src.mac)
        self.ip_row = Adw.EntryRow(title='Endereço IP (opcional)', text=src.ip)
        for row in (self.name_row, self.mac_row, self.ip_row):
            main.add(row)
        page.add(main)

        self.warning = Adw.PreferencesGroup(visible=False)
        self.warning_row = Adw.ActionRow(use_markup=False)
        self.warning_row.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                              css_classes=['warning']))
        self.warning.add(self.warning_row)
        page.add(self.warning)

        advanced = Adw.PreferencesGroup(title='Avançado')
        self.broadcast_row = Adw.EntryRow(title='Endereço de broadcast (opcional)',
                                          text=src.broadcast)
        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title('Porta UDP')
        self.port_row.set_subtitle('Normalmente 9 ou 7')
        self.port_row.set_value(src.port)
        advanced.add(self.broadcast_row)
        advanced.add(self.port_row)
        page.add(advanced)

        if device:
            danger = Adw.PreferencesGroup()
            remove = Adw.ButtonRow(title='Remover computador', css_classes=['destructive-action'])
            remove.connect('activated', self._on_remove)
            danger.add(remove)
            page.add(danger)

        for row in (self.name_row, self.mac_row, self.ip_row, self.broadcast_row):
            row.connect('changed', self._validate)
            row.connect('entry-activated', lambda *_: self._on_save())

        view = Adw.ToolbarView(content=page)
        view.add_top_bar(header)
        self.set_child(view)
        self.set_focus(self.mac_row if src.name and not src.mac else self.name_row)
        self._validate()

    @staticmethod
    def _mark(row, ok):
        (row.remove_css_class if ok else row.add_css_class)('error')

    def _validate(self, *_):
        name = self.name_row.get_text().strip()
        mac_text = self.mac_row.get_text().strip()
        ip = self.ip_row.get_text().strip()
        bcast = self.broadcast_row.get_text().strip()
        mac = network.normalize_mac(mac_text)

        mac_ok = mac is not None
        ip_ok = not ip or network.valid_ipv4(ip)
        bcast_ok = not bcast or network.valid_ipv4(bcast)
        self._mark(self.mac_row, mac_ok or not mac_text)
        self._mark(self.ip_row, ip_ok)
        self._mark(self.broadcast_row, bcast_ok)

        warning = None
        if mac and network.is_randomized_mac(mac):
            warning = ('Este MAC parece ser aleatório (privado). Ele pode mudar, e o '
                       'Wake-on-LAN costuma funcionar só pela placa de rede com cabo.')
        other = self.window.store.find_by_mac(mac) if mac else None
        if other and (not self.device or other.id != self.device.id):
            warning = f'Este MAC já está salvo como “{other.name}”.'
        self.warning.set_visible(bool(warning))
        self.warning_row.set_title(warning or '')

        valid = bool(name) and mac_ok and ip_ok and bcast_ok
        self.save_button.set_sensitive(valid)
        return valid

    def _on_save(self, *_):
        if not self._validate():
            return
        device = Device(
            name=self.name_row.get_text().strip(),
            mac=network.normalize_mac(self.mac_row.get_text()),
            ip=self.ip_row.get_text().strip(),
            broadcast=self.broadcast_row.get_text().strip(),
            port=int(self.port_row.get_value()),
        )
        if self.device:
            device.id = self.device.id
        self.window.save_device(device)
        self.close()

    def _on_remove(self, *_):
        alert = Adw.AlertDialog(heading=f'Remover “{self.device.name}”?',
                                body='Você pode adicioná-lo de novo depois.')
        alert.add_response('cancel', 'Cancelar')
        alert.add_response('remove', 'Remover')
        alert.set_response_appearance('remove', Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_close_response('cancel')

        def on_response(_dialog, response):
            if response == 'remove':
                self.window.remove_device(self.device)
                self.close()

        alert.connect('response', on_response)
        alert.present(self)


# --- Procurar na rede --------------------------------------------------------

class ScanPage(Adw.NavigationPage):
    def __init__(self, window):
        super().__init__(title='Procurar na rede', tag='scan')
        self.window = window
        self.scanning = False

        header = Adw.HeaderBar()
        self.refresh_button = Gtk.Button(icon_name='view-refresh-symbolic',
                                         tooltip_text='Procurar novamente')
        self.refresh_button.connect('clicked', lambda *_: self.start())
        header.pack_end(self.refresh_button)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)

        self.loading = Adw.StatusPage(title='Procurando aparelhos…',
                                      description='Isso leva alguns segundos.')
        self.loading.set_paintable(Adw.SpinnerPaintable.new(self.loading))
        self.stack.add_named(self.loading, 'loading')

        self.message = Adw.StatusPage(icon_name='network-offline-symbolic')
        self.stack.add_named(self.message, 'message')

        self.results = Adw.PreferencesPage()
        self.results_group = None
        self.stack.add_named(self.results, 'results')

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_child(view)

    def start(self):
        if self.scanning:
            return
        self.scanning = True
        self.refresh_button.set_sensitive(False)
        self.stack.set_visible_child_name('loading')
        run_async(network.scan, on_done=self._on_done)

    def _on_done(self, result, error):
        self.scanning = False
        self.refresh_button.set_sensitive(True)
        if error:
            self.message.set_title('Não foi possível procurar')
            self.message.set_description(str(error))
            self.stack.set_visible_child_name('message')
            return
        if not result.hosts:
            self.message.set_title('Nenhum aparelho encontrado')
            self.message.set_description('Verifique se o computador está ligado e conectado '
                                         'à mesma rede, e tente de novo.')
            self.stack.set_visible_child_name('message')
            return

        if self.results_group:
            self.results.remove(self.results_group)
        nets = ', '.join(f'{n.network} ({n.iface})' for n in result.networks)
        self.results_group = Adw.PreferencesGroup(
            title=f'{len(result.hosts)} aparelhos em {nets}',
            description='O computador precisa estar ligado para aparecer aqui. Toque nele '
                        'para salvar. Prefira o endereço da conexão com cabo: o Wake-on-LAN '
                        'normalmente não funciona pelo Wi-Fi.')
        for host in result.hosts:
            self.results_group.add(self._host_row(host))
        self.results.add(self.results_group)
        self.stack.set_visible_child_name('results')

    def _host_row(self, host):
        row = Adw.ActionRow(title=host.hostname or host.ip, use_markup=False, activatable=True)
        subtitle = [host.ip] if host.hostname else []
        subtitle += [host.mac, host.iface]
        row.set_subtitle(' · '.join(subtitle))
        icon = 'network-wireless-symbolic' if host.is_gateway else 'computer-symbolic'
        row.add_prefix(Gtk.Image(icon_name=icon))

        saved = self.window.store.find_by_mac(host.mac)
        tags = []
        if saved:
            tags.append('Salvo')
        if host.is_gateway:
            tags.append('Roteador')
        if host.randomized_mac:
            tags.append('MAC aleatório')
        if not host.answered_ping:
            tags.append('Sem ping')
        if tags:
            row.add_suffix(Gtk.Label(label=' · '.join(tags), css_classes=['dim-label', 'caption'],
                                     valign=Gtk.Align.CENTER))
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))

        def on_activated(*_):
            if saved:
                self.window.open_editor(device=saved)
            else:
                name = host.hostname.split('.')[0] if host.hostname else ''
                self.window.open_editor(prefill=Device(name=name, mac=host.mac, ip=host.ip))

        row.connect('activated', on_activated)
        return row


# --- Janela principal ---------------------------------------------------------

class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Despertar',
                         default_width=520, default_height=640)
        self.store = app.store
        self.rows = {}

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)
        self.nav.add(self._build_main_page())

        for name, callback in (('add-device', lambda *_: self.open_editor()),
                               ('scan', lambda *_: self.open_scan())):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', callback)
            self.add_action(action)

        for device in self.store.devices:
            self._add_row(device)
        self._update_stack()

        self.check_all()
        self._status_source = GLib.timeout_add_seconds(STATUS_INTERVAL, self.check_all)
        self.connect('close-request', self._on_close)

    def _build_main_page(self):
        header = Adw.HeaderBar()
        add_menu = Gio.Menu()
        add_menu.append('Procurar na rede', 'win.scan')
        add_menu.append('Adicionar manualmente', 'win.add-device')
        header.pack_start(Gtk.MenuButton(icon_name='list-add-symbolic', menu_model=add_menu,
                                         tooltip_text='Adicionar computador'))
        main_menu = Gio.Menu()
        main_menu.append('Sobre o Despertar', 'app.about')
        header.pack_end(Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=main_menu,
                                       primary=True, tooltip_text='Menu principal'))

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage(
            icon_name=APP_ID, title='Nenhum computador',
            description='Adicione um computador pelo endereço MAC para ligá-lo pela rede, '
                        'ou procure os aparelhos conectados ao seu roteador.')
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          halign=Gtk.Align.CENTER)
        buttons.append(Gtk.Button(label='Procurar na rede', action_name='win.scan',
                                  css_classes=['pill', 'suggested-action']))
        buttons.append(Gtk.Button(label='Adicionar manualmente', action_name='win.add-device',
                                  css_classes=['pill']))
        empty.set_child(buttons)
        self.stack.add_named(empty, 'empty')

        page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(
            title='Computadores',
            description='Precisam estar na mesma rede, com o Wake-on-LAN ativado.')
        page.add(self.group)
        self.stack.add_named(page, 'list')

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        return Adw.NavigationPage(title='Despertar', child=view, tag='main')

    # lista

    def _add_row(self, device):
        row = DeviceRow(self, device)
        self.rows[device.id] = row
        self.group.add(row)
        return row

    def _update_stack(self):
        self.stack.set_visible_child_name('list' if self.rows else 'empty')

    def save_device(self, device):
        self.store.upsert(device)
        row = self.rows.get(device.id)
        if row:
            ip_changed = row.device.ip != device.ip
            row.device = device
            if ip_changed:
                row.online = None
            row.refresh()
        else:
            row = self._add_row(device)
            self.toast(f'“{device.name}” adicionado')
        self._update_stack()
        self._check(row)
        if self.nav.get_visible_page().get_tag() == 'scan':
            self.nav.pop_to_tag('main')

    def remove_device(self, device):
        self.store.remove(device)
        row = self.rows.pop(device.id, None)
        if row:
            row.waking = False
            self.group.remove(row)
        self._update_stack()
        self.toast(f'“{device.name}” removido')

    def open_editor(self, device=None, prefill=None):
        DeviceDialog(self, device=device, prefill=prefill).present(self)

    def open_scan(self):
        if self.nav.find_page('scan'):
            self.nav.pop_to_tag('scan')
            return
        page = ScanPage(self)
        self.nav.push(page)
        page.start()

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=4))

    # ligar e acompanhar

    def wake(self, row):
        device = row.device
        row.waking = True
        row.wake_started = time.monotonic()
        row.refresh('Enviando pacote…')
        run_async(network.wake, device.mac, device.ip, device.broadcast, device.port,
                  on_done=lambda _sent, error: self._on_sent(row, error))

    def _alive(self, row):
        return self.rows.get(row.device.id) is row

    def _on_sent(self, row, error):
        if not self._alive(row):
            return
        name = row.device.name
        if error:
            row.waking = False
            row.refresh()
            self.toast(f'Não foi possível enviar o pacote: {error}')
            return
        if not row.device.ip:
            row.waking = False
            row.refresh()
            self.toast(f'Pacote enviado para “{name}”. Informe o IP para acompanhar se ligou.')
            return
        self._poll(row)

    def _poll(self, row):
        if not self._alive(row) or not row.waking:
            return False
        elapsed = int(time.monotonic() - row.wake_started)
        if elapsed >= WAKE_TIMEOUT:
            row.waking = False
            row.online = False
            row.refresh()
            self.notify(row.device, f'“{row.device.name}” não respondeu',
                        f'O pacote foi enviado, mas não houve resposta em '
                        f'{WAKE_TIMEOUT // 60} minutos.')
            return False
        row.refresh(f'Ligando… {elapsed} s')
        run_async(network.is_up, row.device.ip,
                  on_done=lambda up, _error: self._on_poll(row, up))
        return False

    def _on_poll(self, row, up):
        if not self._alive(row) or not row.waking:
            return
        if up:
            elapsed = int(time.monotonic() - row.wake_started)
            row.waking = False
            row.online = True
            row.refresh()
            self.notify(row.device, f'“{row.device.name}” está ligado',
                        f'Respondeu em {row.device.ip} depois de {elapsed} segundos.')
        else:
            GLib.timeout_add_seconds(POLL_INTERVAL, self._poll, row)

    def notify(self, device, title, body):
        """Toast com a janela em foco; notificação do sistema se estiver em segundo plano."""
        if self.is_active():
            self.toast(title)
        else:
            notification = Gio.Notification.new(title)
            notification.set_body(body)
            self.get_application().send_notification(f'wake-{device.id}', notification)

    # status em segundo plano

    def _check(self, row):
        if row.waking or row.checking or not row.device.ip:
            return
        row.checking = True
        ip = row.device.ip

        def done(up, _error):
            row.checking = False
            if self._alive(row) and not row.waking and row.device.ip == ip:
                row.online = bool(up)
                row.refresh()

        run_async(network.is_up, ip, on_done=done)

    def check_all(self):
        for row in self.rows.values():
            self._check(row)
        return GLib.SOURCE_CONTINUE

    def _on_close(self, *_):
        if self._status_source:
            GLib.source_remove(self._status_source)
            self._status_source = 0
        return False


# --- Aplicativo -----------------------------------------------------------------

class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.store = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.set_accels_for_action('app.quit', ['<Control>q'])
        self.set_accels_for_action('window.close', ['<Control>w'])
        self.set_accels_for_action('win.scan', ['<Control>f'])
        self.set_accels_for_action('win.add-device', ['<Control>n'])
        self.store = DeviceStore()
        for name, callback in (('about', self._on_about), ('quit', lambda *_: self.quit())):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', callback)
            self.add_action(action)

    def do_activate(self):
        window = self.get_active_window() or MainWindow(self)
        window.present()

    def _on_about(self, *_):
        about = Adw.AboutDialog(
            application_name='Despertar',
            application_icon=APP_ID,
            version=VERSION,
            comments='Liga computadores pela rede com Wake-on-LAN e avisa quando eles respondem.',
            license_type=Gtk.License.GPL_3_0,
        )
        about.present(self.get_active_window())


def main():
    return Application().run(sys.argv)
