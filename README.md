# Despertar

A GNOME app (GTK 4 + libadwaita) to wake computers over the network with Wake-on-LAN.

<p align="center">
  <img src="data/screenshots/1-inicio.png" width="32%" alt="Main window">
  <img src="data/screenshots/2-procurar.png" width="32%" alt="Search network">
  <img src="data/screenshots/3-adicionar.png" width="32%" alt="Add computer">
</p>

- Save computers by name, MAC address and (optional) IP address, plus broadcast address and port
- **Wake** sends the magic packet and follows the computer until it responds (ping or TCP ports), with a notification
- **Search Network** scans the local network and lists the IP, MAC and name of each device, like your router's client list

Available in English and Brazilian Portuguese.

## Building the Flatpak

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak-builder --user --install --force-clean --install-deps-from=flathub build-dir io.github.hhsaraiv.Despertar.json
flatpak run io.github.hhsaraiv.Despertar
```

## Running without Flatpak (development)

Requires `python3-gobject`, `gtk4` and `libadwaita` (≥ 1.6):

```sh
./bin/despertar
```

Network code only, without the UI: `cd src && python3 -m despertar.network`

## Translations

Strings live in `po/`. To add a language, copy `po/despertar.pot` to `po/<lang>.po`, translate it and add the language code to `po/LINGUAS`.

## Making Wake-on-LAN work on the target computer

- Enable Wake-on-LAN in the BIOS/UEFI
- Use the wired network card (Wi-Fi almost never wakes a computer)
- On Linux, set the card to magic packet mode: `sudo nmcli connection modify <connection> 802-3-ethernet.wake-on-lan magic`

## License

GPL-3.0-or-later
