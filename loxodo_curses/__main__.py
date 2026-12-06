from __future__ import annotations

import binascii
import curses
import curses.ascii
import os
import re
import shutil
import subprocess
import time
import warnings
import webbrowser
from collections.abc import Callable, Generator
from functools import partial
from threading import Event

import pyotp
from curses_utils2.app import App, escape2terminal, input_search, start_curses_app
from curses_utils2.file_utils import input_file
from curses_utils2.list3_v2 import List3v2, ListProto3
from curses_utils2.record import edit_record, record2str
from curses_utils2.text import win_help
from curses_utils2.utils import RowString, chunkstring
from curses_utils2.win import ask_delete, win_addstr
from curses_utils2.winbox import WinBox, WinProto

from . import __project_name__, __version__
from .passwd_utils import get_new_passwd, get_passwd
from .thread_utils import ClearTimer, StopThread
from .utils import (
    FilterString,
    int2time,
    str2clipboard,
)
from .vault import BadPasswordError, Record, Vault, duplicate_record
from .vault_utils import Record2

HELP = [
    ("F1", "This help screen"),
    ("q, Esc", "Quit the program"),
    ("j, Down", "Move selection down"),
    ("k, Up", "Move selection up"),
    ("PgUp", "Page up"),
    ("PgDown", "Page down"),
    ("g, Home", "Move to first item"),
    ("G, End", "Move to last item"),
    ("Alt-{t,u,m,c,g}", "Sort by title, user, modtime, created, group"),
    ("Alt-{T,U,M,C,G}", "Sort reversed"),
    ("Delete", "Delete current record"),
    ("Insert", "Insert record"),
    ("d", "Duplicate current record"),
    ("e", "Edit current record w/o password"),
    ("E", "Edit current record w/ password"),
    ("L", "Launch URL"),
    ("s", "Search records"),
    ("P", "Change vault password"),
    ("Ctrl-T", "Copy Title to clipboard"),
    ("Ctrl-U", "Copy Username to clipboard"),
    ("Ctrl-P", "Copy Password to clipboard"),
    ("Ctrl-L", "Copy URL to clipboard"),
    ("Ctrl-O", "Copy TOTP to clipboard"),
]

SORT: dict[str, Callable[[Record], tuple]] = {
    't': lambda r: (r.title.lower(), r.user.lower(), r.last_mod),
    'u': lambda r: (r.user.lower(), r.last_mod),
    'm': lambda r: (r.last_mod, r.title.lower(), r.user.lower()),
    'c': lambda r: (r.created, r.title.lower(), r.user.lower()),
    'g': lambda r: (r.group.lower(), r.last_mod),
}

HEADERS: dict[str, str] = {
    't': 'Title',
    'u': 'Username',
    'm': 'ModTime',
    'c': 'Created',
    'g': 'Group',
}

SORT_KEYS = ('t', 'u', 'm', 'c', 'g')
SORT_UP = '\u2191'  # ↑
SORT_DOWN = '\u2193'  # ↓


class Win2(WinProto):
    def __init__(self, app: Main):
        self.app = app
        self.win: curses.window | None = None

    def set_win(self, win: curses.window | None):
        self.win = win

    def refresh(self):
        if not self.win:
            return
        app = self.app
        win = self.win

        win.erase()
        if app.win.win:
            idx = app.win.idx
            if idx < len(app.records):
                r = app.records[idx]
                record2win(r, win)
        win.refresh()


class List1(ListProto3):
    def __init__(self, app: Main):
        self.app = app

    def get_record_str(self, i: int) -> Generator[str]:
        app = self.app
        if not (r := app.get_record(i)):
            yield ''
        else:
            yield app.row_string.value(
                r.title,
                r.user,
                int2time(r.last_mod, '%Y-%m-%d'),
                int2time(r.created, '%Y-%m-%d'),
                r.group,
            )

    def records_len(self) -> int:
        return len(self.app.records)

    def refresh_win_deps(self):
        self.app.win2box.refresh()


class Main(App):  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    def __init__(self, vault: Vault, fpath: str, passwd: bytes, screen):
        super().__init__(screen)

        self.vault = vault
        self.vault_fpath = fpath
        self.vault_passwd = passwd

        curses.init_pair(1, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(2, curses.COLOR_RED, curses.COLOR_BLACK)

        self.filter = FilterString()
        self.sort()

        # title, user, last_mod, created, group
        self.row_string = RowString(35, 30, 11, 11, 0)

        self.win = List3v2(
            List1(self),
            current_color=curses.color_pair(1) | curses.A_BOLD,
        )
        self.listbox = WinBox(self.win, offy=1)

        self.win2box = WinBox(Win2(self))

        self.create_windows()

        self.clear_timer = ClearTimer(10, self.clear_clipboard)

        self.stop = Event()
        self.stop_thread = StopThread(30 * 60, self.stop)  # 30 min
        self.stop_thread.start()

    def sort(self, sortby: str = 't') -> bool:
        if not sortby:
            return False
        if (key := sortby.lower()) not in SORT:
            return False
        sort_f = SORT[key]
        reverse = key != sortby
        self.sortedby = sortby
        self.records = [r for r in self.vault.records if self.filter_record(r)]
        self.records.sort(key=sort_f)
        if reverse:
            self.records.reverse()
        return True

    def sort2(self, sortby: str):
        idx = self.win.idx
        uuid = None
        if idx < len(self.records):
            r = self.records[idx]
            uuid = r.uuid  # to find the record after sorting
        if not self.sort(sortby):
            return
        # find new index of the record
        if uuid:
            g = (i for i, x in enumerate(self.records) if x.uuid == uuid)  # generator
            idx2 = next(g, 0)
        else:
            idx2 = 0
        self.win.idx = idx2
        self.refresh_all()

    def create_windows(self):
        '''
        Loxodo v...file...time...
        Search: ...
        ... header ...
        records ... | record |
            2/3        1/3
        ---------------------
        status ...
        '''
        maxy, maxx = self.screen_size

        cols = maxx
        cols2 = 35
        cols1 = cols - cols2
        min_width1 = sum(self.row_string.widths[:2]) + 3 + 2  # 3 spaces + 2 border
        if no_win2 := (cols - cols2) < min_width1:
            cols1 = cols

        prompt = self.prompt_search = ' Search: '
        len_ = len(prompt)
        self.win_search = self.screen.derwin(1, maxx - len_, 1, len_)

        win = self.screen.derwin(maxy - 3, cols1, 2, 0)
        self.listbox.set_win(win)

        if no_win2:
            win2 = None
        else:
            win2 = self.screen.derwin(maxy - 3, cols2, 2, cols1)
        self.win2box.set_win(win2)

        # status
        self.win3 = self.screen.derwin(1, maxx, maxy - 1, 0)

    def del_record(self, i: int):
        if not (r := self.get_record(i)):
            return
        if ask_delete(self.screen, color=curses.color_pair(2)):
            del self.records[i]
            self.vault.records.remove(r)
            self.vault.write_to_file(self.vault_fpath, self.vault_passwd)
        self.win.refresh()

    def get_record(self, i: int) -> Record | None:
        len_ = len(self.records)
        if not i < len_:
            return None
        return self.records[i]

    def filter_record(self, record):
        return self.filter.found(record.title, record.user, tags=record.group)

    def create_header(self):
        headers = []
        key = self.sortedby.lower()
        reverse = key != self.sortedby
        for key2 in SORT_KEYS:
            title = HEADERS[key2]
            if key == key2:
                if reverse:
                    headers.append(f'{title}({SORT_UP}):')
                else:
                    headers.append(f'{title}({SORT_DOWN}):')
            else:
                headers.append(f'{title}:')
        return self.row_string.value(*headers)

    def refresh_all(self):
        self.screen.erase()
        self.screen.refresh()

        header = self.vault.header
        s = f' {__project_name__} v{__version__}: {self.vault_fpath}, {header.last_save} (F1 - Help)'
        win_addstr(self.screen, 0, 0, s)

        win_addstr(self.screen, 1, 0, self.prompt_search)

        self.win_search.erase()
        win_addstr(self.win_search, 0, 0, self.filter.filter_string)
        self.win_search.refresh()

        self.listbox.refresh(self.create_header())

        self.screen.refresh()

    def run(self):
        self.refresh_all()
        self.input_loop()

    def handle_alt_key(self, ch: int):
        self.stop_thread.reset()
        if (ch2 := chr(ch)).lower() in SORT_KEYS:
            self.sort2(ch2)

    def status(self, s: str):
        win = self.win3
        win.erase()
        win_addstr(win, 0, 1, s)
        win.refresh()

    def search(self):
        self.clear_timer.stop()
        ok, s = input_search(self, self.prompt_search.lstrip())
        if ok:
            self.filter.set(s)
            self.sort2(self.sortedby)

    def run_url(self):
        if not (r := self.get_record(self.win.idx)):
            return
        if not r.url:
            return
        try:
            if shutil.which("xdg-open"):
                subprocess.run(['xdg-open', r.url], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                webbrowser.open(r.url)
        except ImportError:
            self.status(f'Could not load python module "webbrowser" for {r.url=}')

    def user2clipboard(self):
        if not (r := self.get_record(self.win.idx)):
            return
        if r.user:
            self.clear_timer.stop()
            str2clipboard(r.user)
            self.status('Username copied to clipboard')
        else:
            self.status('Username is empty')

    def shutdown(self, *_):
        self.stop.set()
        self.clear_timer.stop()
        str2clipboard('')
        super().shutdown(*_)

    def clear_clipboard(self):
        str2clipboard('')
        self.status('')

    def passwd2clipboard(self):
        if not (r := self.get_record(self.win.idx)):
            return
        if r.passwd:
            with self.clear_timer.stop_start():
                str2clipboard(r.passwd)
            self.status('Password copied to clipboard')
        else:
            self.status('Password is empty')

    def totp2clipboard(self):
        if not (r := self.get_record(self.win.idx)):
            return
        passwd2 = r.passwd.replace(' ', '')  # A B -> AB
        m = re.match(r'([a-z0-9]+):', passwd2, flags=re.ASCII + re.IGNORECASE)  # sha1:....
        if m:
            digest = m.group(1)
            passwd2 = passwd2[len(digest) + 1 :]
        else:
            digest = 'sha1'
        try:
            with warnings.catch_warnings(record=True) as w:
                # InsecureSecretWarning:
                # Loaded a 80-bit OTP secret. Use a secret of at least 128 bits
                totp = pyotp.TOTP(passwd2, digest=digest).now()
            with self.clear_timer.stop_start():
                str2clipboard(totp)
            totp2 = ' '.join([totp[i : i + 3] for i in range(0, len(totp), 3)])  # 123 456 ...
            suff = ''
            if w:
                suff = f': {w[-1].message!s}'
            self.status(f'TOTP({digest}): {totp2}{suff}')
        except (RuntimeError, binascii.Error, ValueError):
            # ValueError: totp: bad digest
            self.status('TOTP error')

    def url2clipboard(self):
        if not (r := self.get_record(self.win.idx)):
            return
        if r.url:
            self.clear_timer.stop()
            str2clipboard(r.url)
            self.status('URL copied to clipboard')
        else:
            self.status('URL is empty')

    def title2clipboard(self):
        if not (r := self.get_record(self.win.idx)):
            return
        if r.title:
            self.clear_timer.stop()
            str2clipboard(r.title)
            self.status('Title copied to clipboard')
        else:
            self.status('URL is empty')

    def input_loop(self):  # pylint: disable=too-many-branches,too-many-statements
        for char_ord in self.getch():
            self.stop_thread.reset()
            char = chr(char_ord)

            if char_ord == curses.KEY_DC:  # delete
                self.del_record(self.win.idx)
            elif char_ord == curses.KEY_IC:  # insert
                self.insert_record(self.win.idx)
            elif self.win.handle_input(char_ord):
                pass
            elif char == 'e':
                self.edit_record(self.win.idx)  # not using curses
            elif char == 'd':
                self.duplicate_record(self.win.idx)  # not using curses
            elif char == 's':
                self.search()
            elif char == 'E':
                self.edit_record(self.win.idx, passwd=True)  # not using curses
            elif char == 'P':
                self.change_vault_passwd()  # not using curses
            elif char == 'L':
                self.run_url()
            elif char_ord == curses.KEY_F1:
                win = self.win.win
                if win:
                    win_help(win, HELP)
                    self.refresh_all()
            elif char_ord == 12:  # ^L
                self.url2clipboard()
            elif char_ord == 21:  # ^U
                self.user2clipboard()
            elif char_ord == 16:  # ^P
                self.passwd2clipboard()
            elif char_ord == 20:  # ^T
                self.title2clipboard()
            elif char_ord == 15:  # ^O
                self.totp2clipboard()
            else:
                name = curses.keyname(char_ord).decode('utf-8')
                self.status(f'{char_ord=}, {name=}')

    def edit_record(self, i: int, passwd=False):
        if not (r := self.get_record(i)):
            return
        self.clear_timer.stop()
        with escape2terminal(self):
            if edit_record(Record2(r, passwd=passwd)):
                try:
                    print('Wait ...')
                    self.vault.write_to_file(self.vault_fpath, self.vault_passwd)
                    print('OK')
                except KeyboardInterrupt:
                    print('Failed')
                    time.sleep(0.5)
        self.win.refresh()

    def change_vault_passwd(self):
        with escape2terminal(self):
            passwd = get_new_passwd(self.vault_passwd.decode('utf-8'))
            if passwd:
                try:
                    bytes_ = passwd.encode('utf-8')
                    print('Wait ...')
                    self.vault.write_to_file(self.vault_fpath, bytes_)
                    self.vault_passwd = bytes_
                    print('OK')
                except KeyboardInterrupt:
                    print('Failed')
                    time.sleep(0.5)

    def duplicate_record(self, i: int):
        if not (r := self.get_record(i)):
            return
        self.clear_timer.stop()
        r2 = duplicate_record(r)
        with escape2terminal(self):
            if edit_record(Record2(r2, passwd=True)):
                try:
                    print('Wait ...')
                    self.vault.records.append(r2)
                    self.vault.write_to_file(self.vault_fpath, self.vault_passwd)
                    self.records.insert(i, r2)
                    print('OK')
                except KeyboardInterrupt:
                    print('Failed')
                    time.sleep(0.5)
        self.win.refresh()

    def insert_record(self, i: int):
        r = Record.create()
        self.clear_timer.stop()
        with escape2terminal(self):
            if edit_record(Record2(r, passwd=True)):
                try:
                    print('Wait ...')
                    self.vault.records.append(r)
                    self.vault.write_to_file(self.vault_fpath, self.vault_passwd)
                    self.records.insert(i, r)
                    print('OK')
                except KeyboardInterrupt:
                    print('Failed')
                    time.sleep(0.5)
        self.win.refresh()


def record2win(r: Record, win):
    rows, cols = win.getmaxyx()
    row = -1

    # time
    for i, prefix in [(r.created, 'Created'), (r.last_mod, 'Modified')]:
        row += 1
        s = int2time(i, '%Y-%m-%d %H:%M:%S')
        win_addstr(win, row, 0, f'{prefix}: {s}')

    # separator
    row += 1
    win_addstr(win, row, 0, '')

    # record
    for line in record2str(Record2(r, passwd=False)).splitlines():
        for s in chunkstring(line, cols):
            row += 1
            if not row < rows:
                return
            win_addstr(win, row, 0, s)


def main2(vault: Vault, fpath: str, passwd: bytes, screen):
    app = Main(vault, fpath, passwd, screen)
    app.run()


def main():
    print(f'{__project_name__} v{__version__}')
    try:
        fpath = input_file('Pwsafe file: ')
        if not os.path.exists(fpath):
            print(f'New vault: {fpath}')
        while True:
            try:
                passwd: bytes = get_passwd('Password: ').encode('utf-8')
                if os.path.isfile(fpath):
                    vault = Vault(passwd, fpath)
                else:
                    vault = Vault.create(passwd, fpath)
                break
            except BadPasswordError:
                print('bad password!')
                continue
    except KeyboardInterrupt:
        return
    main2_ = partial(main2, vault, fpath, passwd)
    start_curses_app(main2_, __project_name__, __version__)


if __name__ == '__main__':
    main()
