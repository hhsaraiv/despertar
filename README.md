# Despertar

App GNOME (GTK4 + libadwaita) para ligar computadores pela rede com Wake-on-LAN.

- Salva computadores (nome, MAC, IP opcional, broadcast e porta avançados)
- Botão **Ligar**: envia o magic packet e acompanha até o computador responder (ping ou portas TCP), com notificação
- **Procurar na rede**: varre a rede local e lista IP, MAC e nome de cada aparelho (como a lista de clientes do roteador)

<p align="center">
  <img src="data/screenshots/1-inicio.png" width="32%" alt="Tela inicial">
  <img src="data/screenshots/2-procurar.png" width="32%" alt="Procurar na rede">
  <img src="data/screenshots/3-adicionar.png" width="32%" alt="Adicionar computador">
</p>

## Build do Flatpak

```sh
flatpak install flathub org.gnome.Platform//50 org.gnome.Sdk//50
flatpak-builder --user --install --force-clean build-dir io.github.hhsaraiv.Despertar.json
flatpak run io.github.hhsaraiv.Despertar
```

Se o runtime 50 não estiver mais disponível, troque `runtime-version` no manifesto pela versão atual
(`flatpak remote-ls flathub --runtime | grep org.gnome.Platform`).

## Rodar sem Flatpak (desenvolvimento)

Precisa de `python3-gobject`, `gtk4` e `libadwaita` (≥ 1.6):

```sh
./bin/despertar
```

Testar só a parte de rede, sem interface: `cd src && python3 -m despertar.network`

## Para o Wake-on-LAN funcionar no computador de destino

- Ativar Wake-on-LAN na BIOS/UEFI
- Usar a placa com cabo (Wi-Fi quase nunca acorda o computador)
- No Linux, deixar a placa no modo `g`: `sudo nmcli connection modify <conexão> 802-3-ethernet.wake-on-lan magic`
