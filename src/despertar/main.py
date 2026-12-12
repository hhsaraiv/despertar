"""Despertar — wake computers over the network (Wake-on-LAN)."""

import json
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from gettext import gettext as _
from gettext import ngettext

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import network  # noqa: E402

APP_ID = 'io.github.hhsaraiv.Despertar'
VERSION = '1.1.0'
WAKE_TIMEOUT = 120    # seconds to wait for the computer to answer
POLL_INTERVAL = 2     # seconds between checks while waking
STATUS_INTERVAL = 20  # seconds between background status checks


def run_async(func, *args, on_done=None):
    """Run func(*args) in a thread and call on_done(result, error) on the UI thread."""
    def worker():
        try:
            result, error = func(*args), None
        except Exception as e:  # noqa: BLE001 — shown to the user
            result, error = None, e
        if on_done:
            GLib.idle_add(lambda: on_done(result, error) and False)

    threading.Thread(target=worker, daemon=True).start()


# --- Data ----------------------------------------------------------------------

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
            print(f'despertar: could not read {self.path}: {e}', file=sys.stderr)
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


# --- Computer row on the main page -------------------------------------------

class DeviceRow(Adw.ActionRow):
    def __init__(self, window, device):
        super().__init__(activatable=True, use_markup=False)
        self.window = window
        self.device = device
        self.online = None      # None = unknown
        self.waking = False
        self.checking = False
        self.wake_started = 0.0

        self.status_icon = Gtk.Image(icon_name='computer-symbolic', pixel_size=24)
        self.add_prefix(self.status_icon)

        self.spinner = Adw.Spinner(visible=False)
        self.add_suffix(self.spinner)

        # Translators: button that sends the Wake-on-LAN packet
        self.wake_button = Gtk.Button(label=_('Wake'), valign=Gtk.Align.CENTER,
                                      css_classes=['suggested-action'])
        self.wake_button.connect('clicked', lambda *_args: window.wake(self))
        self.add_suffix(self.wake_button)
        self.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))

        self.connect('activated', lambda *_args: window.open_editor(device=self.device))
        self.refresh()

    def refresh(self, detail=None):
        d = self.device
        self.set_title(d.name)
        if detail:
            state = detail
        elif self.online is True:
            state = _('On')
        elif self.online is False:
            state = _('Off')
        else:
            state = None
        parts = [p for p in (state, d.ip, d.mac) if p]
        self.set_subtitle(' · '.join(parts))

        for css in ('success', 'dim-label'):
            self.status_icon.remove_css_class(css)
        if self.online:
            self.status_icon.add_css_class('success')
            self.status_icon.set_tooltip_text(_('On'))
        else:
            self.status_icon.add_css_class('dim-label')
            self.status_icon.set_tooltip_text(_('Off') if self.online is False else None)

        self.spinner.set_visible(self.waking)
        self.wake_button.set_visible(not self.waking and not self.online)


# --- Add/edit dialog ---------------------------------------------------------

class DeviceDialog(Adw.Dialog):
    def __init__(self, window, device=None, prefill=None):
        super().__init__(title=_('Edit Computer') if device else _('Add Computer'),
                         content_width=440)
        self.window = window
        self.device = device
        src = device or prefill or Device(name='', mac='')

        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda *_args: self.close())
        header.pack_start(cancel)
        self.save_button = Gtk.Button(label=_('Save'), css_classes=['suggested-action'])
        self.save_button.connect('clicked', self._on_save)
        header.pack_end(self.save_button)

        page = Adw.PreferencesPage()

        main = Adw.PreferencesGroup(
            description=_('The IP address is optional, but without it there is no way '
                          'to know when the computer is on.'))
        self.name_row = Adw.EntryRow(title=_('Name'), text=src.name)
        self.mac_row = Adw.EntryRow(title=_('MAC Address'), text=src.mac)
        self.ip_row = Adw.EntryRow(title=_('IP Address (optional)'), text=src.ip)
        for row in (self.name_row, self.mac_row, self.ip_row):
            main.add(row)
        page.add(main)

        self.warning = Adw.PreferencesGroup(visible=False)
        self.warning_row = Adw.ActionRow(use_markup=False)
        self.warning_row.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                              css_classes=['warning']))
        self.warning.add(self.warning_row)
        page.add(self.warning)

        advanced = Adw.PreferencesGroup(title=_('Advanced'))
        self.broadcast_row = Adw.EntryRow(title=_('Broadcast Address (optional)'),
                                          text=src.broadcast)
        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title(_('UDP Port'))
        self.port_row.set_subtitle(_('Usually 9 or 7'))
        self.port_row.set_value(src.port)
        advanced.add(self.broadcast_row)
        advanced.add(self.port_row)
        page.add(advanced)

        if device:
            danger = Adw.PreferencesGroup()
            remove = Adw.ButtonRow(title=_('Remove Computer'),
                                   css_classes=['destructive-action'])
            remove.connect('activated', self._on_remove)
            danger.add(remove)
            page.add(danger)

        for row in (self.name_row, self.mac_row, self.ip_row, self.broadcast_row):
            row.connect('changed', self._validate)
            row.connect('entry-activated', lambda *_args: self._on_save())

        view = Adw.ToolbarView(content=page)
        view.add_top_bar(header)
        self.set_child(view)
        self.set_focus(self.mac_row if src.name and not src.mac else self.name_row)
        self._validate()

    @staticmethod
    def _mark(row, ok):
        (row.remove_css_class if ok else row.add_css_class)('error')

    def _validate(self, *_args):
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
            warning = _('This looks like a random (private) MAC address. It may change, '
                        'and Wake-on-LAN usually only works over a wired network card.')
        other = self.window.store.find_by_mac(mac) if mac else None
        if other and (not self.device or other.id != self.device.id):
            warning = _('This MAC address is already saved as “{name}”.').format(
                name=other.name)
        self.warning.set_visible(bool(warning))
        self.warning_row.set_title(warning or '')

        valid = bool(name) and mac_ok and ip_ok and bcast_ok
        self.save_button.set_sensitive(valid)
        return valid

    def _on_save(self, *_args):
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

    def _on_remove(self, *_args):
        alert = Adw.AlertDialog(
            heading=_('Remove “{name}”?').format(name=self.device.name),
            body=_('You can add it again later.'))
        alert.add_response('cancel', _('Cancel'))
        alert.add_response('remove', _('Remove'))
        alert.set_response_appearance('remove', Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_close_response('cancel')

        def on_response(_dialog, response):
            if response == 'remove':
                self.window.remove_device(self.device)
                self.close()

        alert.connect('response', on_response)
        alert.present(self)


# --- Search the network ------------------------------------------------------

class ScanPage(Adw.NavigationPage):
    def __init__(self, window):
        super().__init__(title=_('Search Network'), tag='scan')
        self.window = window
        self.scanning = False

        header = Adw.HeaderBar()
        self.refresh_button = Gtk.Button(icon_name='view-refresh-symbolic',
                                         tooltip_text=_('Search Again'))
        self.refresh_button.connect('clicked', lambda *_args: self.start())
        header.pack_end(self.refresh_button)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)

        self.loading = Adw.StatusPage(title=_('Searching for Devices…'),
                                      description=_('This takes a few seconds.'))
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
            self.message.set_title(_('Could Not Search'))
            self.message.set_description(str(error))
            self.stack.set_visible_child_name('message')
            return
        if not result.hosts:
            self.message.set_title(_('No Devices Found'))
            self.message.set_description(_('Make sure the computer is on and connected to '
                                           'the same network, then try again.'))
            self.stack.set_visible_child_name('message')
            return

        if self.results_group:
            self.results.remove(self.results_group)
        nets = ', '.join(f'{n.network} ({n.iface})' for n in result.networks)
        count = len(result.hosts)
        self.results_group = Adw.PreferencesGroup(
            title=ngettext('{count} device on {networks}', '{count} devices on {networks}',
                           count).format(count=count, networks=nets),
            description=_('The computer must be on to show up here. Select it to save it. '
                          'Prefer the address of the wired connection: Wake-on-LAN usually '
                          'does not work over Wi-Fi.'))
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
            tags.append(_('Saved'))
        if host.is_gateway:
            tags.append(_('Router'))
        if host.randomized_mac:
            tags.append(_('Random MAC'))
        if not host.answered_ping:
            tags.append(_('No Ping'))
        if tags:
            row.add_suffix(Gtk.Label(label=' · '.join(tags), css_classes=['dim-label', 'caption'],
                                     valign=Gtk.Align.CENTER))
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))

        def on_activated(*_args):
            if saved:
                self.window.open_editor(device=saved)
            else:
                name = host.hostname.split('.')[0] if host.hostname else ''
                self.window.open_editor(prefill=Device(name=name, mac=host.mac, ip=host.ip))

        row.connect('activated', on_activated)
        return row


# --- Main window -----------------------------------------------------------------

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

        for name, callback in (('add-device', lambda *_args: self.open_editor()),
                               ('scan', lambda *_args: self.open_scan())):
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
        add_menu.append(_('Search Network'), 'win.scan')
        add_menu.append(_('Add Manually'), 'win.add-device')
        header.pack_start(Gtk.MenuButton(icon_name='list-add-symbolic', menu_model=add_menu,
                                         tooltip_text=_('Add Computer')))
        main_menu = Gio.Menu()
        main_menu.append(_('About Despertar'), 'app.about')
        header.pack_end(Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=main_menu,
                                       primary=True, tooltip_text=_('Main Menu')))

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage(
            icon_name=APP_ID, title=_('No Computers'),
            description=_('Add a computer by its MAC address to wake it over the network, '
                          'or search for the devices connected to your router.'))
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          halign=Gtk.Align.CENTER)
        buttons.append(Gtk.Button(label=_('Search Network'), action_name='win.scan',
                                  css_classes=['pill', 'suggested-action']))
        buttons.append(Gtk.Button(label=_('Add Manually'), action_name='win.add-device',
                                  css_classes=['pill']))
        empty.set_child(buttons)
        self.stack.add_named(empty, 'empty')

        page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(
            title=_('Computers'),
            description=_('They must be on the same network, with Wake-on-LAN enabled.'))
        page.add(self.group)
        self.stack.add_named(page, 'list')

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        return Adw.NavigationPage(title='Despertar', child=view, tag='main')

    # list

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
            self.toast(_('“{name}” added').format(name=device.name))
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
        self.toast(_('“{name}” removed').format(name=device.name))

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

    # wake and follow

    def wake(self, row):
        device = row.device
        row.waking = True
        row.wake_started = time.monotonic()
        row.refresh(_('Sending packet…'))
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
            self.toast(_('Could not send the packet: {error}').format(error=error))
            return
        if not row.device.ip:
            row.waking = False
            row.refresh()
            self.toast(_('Packet sent to “{name}”. Add its IP address to know when it is on.')
                       .format(name=name))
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
            minutes = WAKE_TIMEOUT // 60
            self.notify(row.device,
                        _('“{name}” did not respond').format(name=row.device.name),
                        ngettext('The packet was sent, but there was no response '
                                 'within {minutes} minute.',
                                 'The packet was sent, but there was no response '
                                 'within {minutes} minutes.', minutes).format(minutes=minutes))
            return False
        row.refresh(_('Waking… {seconds} s').format(seconds=elapsed))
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
            self.notify(row.device,
                        _('“{name}” is on').format(name=row.device.name),
                        ngettext('Responded at {ip} after {seconds} second.',
                                 'Responded at {ip} after {seconds} seconds.',
                                 elapsed).format(ip=row.device.ip, seconds=elapsed))
        else:
            GLib.timeout_add_seconds(POLL_INTERVAL, self._poll, row)

    def notify(self, device, title, body):
        """Toast when the window is focused; system notification when in the background."""
        if self.is_active():
            self.toast(title)
        else:
            notification = Gio.Notification.new(title)
            notification.set_body(body)
            self.get_application().send_notification(f'wake-{device.id}', notification)

    # background status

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

    def _on_close(self, *_args):
        if self._status_source:
            GLib.source_remove(self._status_source)
            self._status_source = 0
        return False


# --- Application -------------------------------------------------------------------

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
        for name, callback in (('about', self._on_about), ('quit', lambda *_args: self.quit())):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', callback)
            self.add_action(action)

    def do_activate(self):
        window = self.get_active_window() or MainWindow(self)
        window.present()

    def _on_about(self, *_args):
        about = Adw.AboutDialog(
            application_name='Despertar',
            application_icon=APP_ID,
            developer_name='hhsaraiv',
            version=VERSION,
            website='https://github.com/hhsaraiv/despertar',
            issue_url='https://github.com/hhsaraiv/despertar/issues',
            comments=_('Wakes computers over the network with Wake-on-LAN and tells you '
                       'when they respond.'),
            license_type=Gtk.License.GPL_3_0,
        )
        about.present(self.get_active_window())


def main():
    return Application().run(sys.argv)
