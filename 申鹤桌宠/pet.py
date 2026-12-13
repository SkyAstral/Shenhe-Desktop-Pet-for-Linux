#!/usr/bin/env python3
"""申鹤 Linux 桌宠：PyQt5 透明窗口和本地交互。"""
import argparse
import ctypes
import ctypes.util
import os
import math
import random
import subprocess
import sys
import time
from pathlib import Path

from PyQt5.QtCore import QPoint, QRect, QRectF, QSettings, Qt, QTimer, QLockFile, QStandardPaths, QObject, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPixmap, QBitmap, QRegion, QPen, QPainterPath
from PyQt5.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

ROOT = Path(__file__).resolve().parent
FRAME_NAMES = ['idle', 'blink', 'happy', 'wave', 'sleep', 'walk1', 'walk2', 'jump']


CONTROL_NAME = 'starry-shenhe-pet-' + str(os.getuid())


class XKeyEvent(ctypes.Structure):
    _fields_ = [('type', ctypes.c_int), ('serial', ctypes.c_ulong),
                ('send_event', ctypes.c_int), ('display', ctypes.c_void_p),
                ('window', ctypes.c_ulong), ('root', ctypes.c_ulong),
                ('subwindow', ctypes.c_ulong), ('time', ctypes.c_ulong),
                ('x', ctypes.c_int), ('y', ctypes.c_int),
                ('x_root', ctypes.c_int), ('y_root', ctypes.c_int),
                ('state', ctypes.c_uint), ('keycode', ctypes.c_uint),
                ('same_screen', ctypes.c_int)]


class GlobalVisibilityShortcut(QObject):
    """Grab Ctrl+Alt+H through a dedicated X11 connection, including lock modifiers."""
    activated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.display = None
        self.pressed = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        if QApplication.platformName() != 'xcb':
            return
        library = ctypes.util.find_library('X11')
        if not library:
            return
        self.x = ctypes.CDLL(library)
        signatures = {
            'XOpenDisplay': ([ctypes.c_char_p], ctypes.c_void_p),
            'XDefaultRootWindow': ([ctypes.c_void_p], ctypes.c_ulong),
            'XStringToKeysym': ([ctypes.c_char_p], ctypes.c_ulong),
            'XKeysymToKeycode': ([ctypes.c_void_p, ctypes.c_ulong], ctypes.c_uint),
            'XGrabKey': ([ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int], ctypes.c_int),
            'XUngrabKey': ([ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong], ctypes.c_int),
            'XSync': ([ctypes.c_void_p, ctypes.c_int], ctypes.c_int),
            'XPending': ([ctypes.c_void_p], ctypes.c_int),
            'XNextEvent': ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
            'XCloseDisplay': ([ctypes.c_void_p], ctypes.c_int),
            'XkbSetDetectableAutoRepeat': ([ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)], ctypes.c_int),
            'XSetErrorHandler': ([ctypes.c_void_p], ctypes.c_void_p),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.x, name)
            fn.argtypes = args
            fn.restype = result
        self.display = self.x.XOpenDisplay(None)
        if not self.display:
            return
        supported = ctypes.c_int()
        self.x.XkbSetDetectableAutoRepeat(self.display, 1, ctypes.byref(supported))
        self.root = self.x.XDefaultRootWindow(self.display)
        self.key = self.x.XKeysymToKeycode(self.display, self.x.XStringToKeysym(b'h'))
        # Accept Caps Lock, Num Lock and Scroll Lock states without weakening Ctrl+Alt.
        self.modifiers = [4 | 8 | locks for locks in (0, 2, 16, 128, 2|16, 2|128, 16|128, 2|16|128)]
        errors = []
        handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        handler = handler_type(lambda display, error: errors.append(True) or 0)
        previous = self.x.XSetErrorHandler(ctypes.cast(handler, ctypes.c_void_p))
        try:
            for modifiers in self.modifiers:
                self.x.XGrabKey(self.display, self.key, modifiers, self.root, 0, 1, 1)
            self.x.XSync(self.display, 0)
        finally:
            self.x.XSetErrorHandler(previous)
        if errors or not self.key:
            self.close()
            print('Ctrl+Alt+H 未能注册，请使用托盘或再次点击启动图标切换显隐。', file=sys.stderr)
            return
        self.timer.start(40)

    @property
    def available(self):
        return bool(self.display)

    def poll(self):
        event = (ctypes.c_long * 24)()
        while self.display and self.x.XPending(self.display):
            self.x.XNextEvent(self.display, ctypes.byref(event))
            key = ctypes.cast(ctypes.byref(event), ctypes.POINTER(XKeyEvent)).contents
            if key.keycode != self.key:
                continue
            if key.type == 2 and not self.pressed:
                self.pressed = True
                self.activated.emit()
            elif key.type == 3:
                self.pressed = False

    def close(self):
        self.timer.stop()
        if self.display:
            for modifiers in self.modifiers:
                self.x.XUngrabKey(self.display, self.key, modifiers, self.root)
            self.x.XCloseDisplay(self.display)
            self.display = None


def send_control(command):
    socket = QLocalSocket()
    socket.connectToServer(CONTROL_NAME)
    if not socket.waitForConnected(500):
        return False
    socket.write((command + '\n').encode('ascii'))
    sent = socket.waitForBytesWritten(500)
    socket.disconnectFromServer()
    return sent


class VisibilityControl(QObject):
    def __init__(self, pet):
        super().__init__(pet)
        self.pet = pet
        self.clients = set()
        QLocalServer.removeServer(CONTROL_NAME)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self.accept_connections)
        if not self.server.listen(CONTROL_NAME):
            raise RuntimeError('无法创建桌宠控制接口：' + self.server.errorString())

    def accept_connections(self):
        while self.server.hasPendingConnections():
            client = self.server.nextPendingConnection()
            self.clients.add(client)
            client.readyRead.connect(lambda c=client: self.receive(c))
            client.disconnected.connect(lambda c=client: self.release(c))
            self.receive(client)

    def receive(self, client):
        while client.canReadLine():
            command = bytes(client.readLine()).decode('ascii', errors='ignore').strip()
            if command == 'toggle':
                self.pet.toggle_visibility()
            elif command == 'show':
                self.pet.show_pet()
            elif command == 'hide':
                self.pet.hide_pet()

    def release(self, client):
        self.receive(client)
        self.clients.discard(client)
        client.deleteLater()


class Pet(QWidget):
    def __init__(self, test=False):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setWindowTitle('申鹤桌宠')
        self.setToolTip('Ctrl+Alt+H 显示/隐藏 · 拖动移动 · 双击跳跃 · 右键菜单')
        self.test = test
        self.settings = QSettings('Starry', 'ShenheDesktopPet')
        self.frames = {}
        # 图集按四列两行排列，内缩两像素避开相邻动作的边缘。
        sheet = QPixmap(str(ROOT / 'assets' / 'ice.png'))
        if sheet.isNull():
            sys.exit('无法加载申鹤动作图集 assets/ice.png')
        for index, name in enumerate(FRAME_NAMES):
            row, column = divmod(index, 4)
            x = round(column * sheet.width() / 4)
            y = round(row * sheet.height() / 2)
            self.frames[name] = sheet.copy(x + 2, y + 2, 439, 439)
        self.size_px = max(140, min(420, self.settings.value('size', 260, type=int)))
        self.resize(self.size_px, self.size_px + 70)
        self.state = 'idle'
        self.started = time.monotonic()
        self.state_until = 0
        self.next_blink = self.started + 3
        self.next_action = self.started + 10
        self.blink_until = 0
        self.bubble = ''
        self.bubble_until = 0
        self.wander = self.settings.value('wander', False, type=bool)
        self.direction = 1
        self.drag_origin = None
        self.drag_moved = False
        self.walk_step = 0
        self.last_tick = self.started
        self.canvas = QImage()
        self.tray = None
        self.shortcut = GlobalVisibilityShortcut(self) if not test else None
        if self.shortcut:
            self.shortcut.activated.connect(self.toggle_visibility)
        self.install_tray()
        area = QApplication.primaryScreen().availableGeometry()
        self.move(self.settings.value('x', area.right() - self.width() - 40, type=int),
                  self.settings.value('y', area.bottom() - self.height() - 20, type=int))
        self.clamp_position()
        for screen in QApplication.screens():
            screen.availableGeometryChanged.connect(self.clamp_position)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(50)
        self.click_timer = QTimer(self)
        self.click_timer.setSingleShot(True)
        self.click_timer.timeout.connect(self.pet_me)
        self.say('申鹤前来相伴。再次启动可切换显隐。', 5)
        self.tick()

    def install_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(QIcon(str(ROOT / 'assets' / 'shenhe-portrait-v2.png')), self)
        self.tray.setToolTip('申鹤桌宠 · 单击显示/隐藏')
        self.tray.setContextMenu(self.menu())
        self.tray.activated.connect(self.tray_clicked)
        self.tray.show()

    def show_pet(self):
        self.clamp_position()
        self.last_tick = time.monotonic()
        self.timer.start(50)
        self.render_canvas(self.last_tick)
        self.show()
        self.raise_()
        self.update()

    def hide_pet(self):
        self.click_timer.stop()
        self.drag_origin = None
        self.unsetCursor()
        self.timer.stop()
        self.hide()

    def toggle_visibility(self):
        if self.isVisible():
            self.hide_pet()
        else:
            self.show_pet()

    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_visibility()

    def menu(self):
        menu = QMenu(self)
        menu.setStyleSheet('QMenu { background: #f6f3ff; color: #39365b; border: 1px solid #c5b9e5; padding: 6px; } QMenu::item { padding: 7px 20px; } QMenu::item:selected { background: #ded7fa; }')
        menu.addAction('打开终端进入 Codex', self.open_codex)
        menu.addAction('打开终端进入 humble 容器', self.open_humble)
        menu.addSeparator()
        menu.addAction('摸摸申鹤', self.pet_me)
        menu.addAction('跳一下', lambda: self.act('jump', 0.9))
        menu.addAction('打招呼', lambda: self.act('wave', 2.4, '有何需要，唤我便好。'))
        menu.addAction('睡觉 / 唤醒', self.toggle_sleep)
        walk = menu.addAction('自由散步')
        walk.setCheckable(True)
        walk.setChecked(self.wander)
        walk.triggered.connect(self.toggle_wander)
        sizes = menu.addMenu('桌宠大小')
        for label, size in [('小 · 180', 180), ('中 · 260', 260), ('大 · 340', 340)]:
            sizes.addAction(label, lambda checked=False, value=size: self.set_size(value))
        menu.addAction('回到屏幕右下角', self.home)
        visibility = menu.addAction('')
        visibility.triggered.connect(self.toggle_visibility)
        def refresh_visibility():
            suffix = '（Ctrl+Alt+H）' if self.shortcut and self.shortcut.available else '（再次启动可恢复）'
            visibility.setText(('隐藏桌宠' if self.isVisible() else '显示桌宠') + suffix)
        menu.aboutToShow.connect(refresh_visibility)
        refresh_visibility()
        menu.addSeparator()
        menu.addAction('退出桌宠', self.close)
        return menu

    def open_terminal(self, command):
        try:
            subprocess.Popen(
                ['/usr/bin/terminator', '--no-dbus', '--working-directory=' + str(Path.home()),
                 '-x', '/bin/bash', '--noprofile', '--norc', '-c', command],
                start_new_session=True)
        except OSError as error:
            self.say('无法打开终端：' + str(error), 6)

    def open_codex(self):
        self.open_terminal('"$HOME/.local/bin/codex-auto"; exec /bin/bash -i')

    def open_humble(self):
        self.open_terminal('/bin/bash "' + str(ROOT / '进入humble容器.sh') + '"; exec /bin/bash -i')

    def toggle_wander(self, checked):
        self.wander = checked
        if not checked and self.state == 'walk':
            self.act('idle', 0)

    def set_size(self, value):
        self.size_px = value
        self.resize(value, value + 70)
        self.clamp_position()
        self.render_canvas(time.monotonic())
        self.update()

    def area(self):
        screen = QApplication.screenAt(self.geometry().center()) or QApplication.primaryScreen()
        return screen.availableGeometry()

    def clamp_position(self, *unused):
        area = self.area()
        x = max(area.left(), min(self.x(), max(area.left(), area.right() - self.width() + 1)))
        y = max(area.top(), min(self.y(), max(area.top(), area.bottom() - self.height() + 1)))
        self.move(x, y)

    def home(self):
        area = self.area()
        self.move(area.right() - self.width() - 20, area.bottom() - self.height() - 10)
        self.clamp_position()
        self.show_pet()

    def say(self, text, duration=3):
        self.bubble = text
        self.bubble_until = time.monotonic() + duration

    def act(self, state, duration, text=None):
        self.state = state
        self.started = time.monotonic()
        self.state_until = self.started + duration
        if text:
            self.say(text)

    def pet_me(self):
        self.act('happy', 2.2, random.choice(['嗯……这样便好。', '有你在，心中安宁。', '我会在这里陪你。']))

    def toggle_sleep(self):
        if self.state == 'sleep':
            self.act('wave', 2, '我醒了。')
        else:
            self.act('sleep', float('inf'), '稍作歇息……')

    def tick(self):
        now = time.monotonic()
        dt = min(now - self.last_tick, 0.1)
        self.last_tick = now
        if self.drag_origin is not None:
            self.render_canvas(now)
            self.update()
            return
        if self.state != 'idle' and now >= self.state_until:
            self.act('idle', 0)
        if self.state == 'idle':
            if now >= self.next_blink:
                self.blink_until = now + 0.18
                self.next_blink = now + random.uniform(3, 6)
            if now >= self.next_action:
                self.next_action = now + random.uniform(12, 22)
                if self.wander:
                    self.direction = random.choice([-1, 1])
                    self.act('walk', random.uniform(2, 4))
        if self.state == 'walk':
            area = self.area()
            edge = max(area.left(), area.right() - self.width() + 1)
            next_x = self.x() + self.direction * max(1, round(45 * dt))
            if next_x < area.left() or next_x > edge:
                self.direction *= -1
            self.move(max(area.left(), min(next_x, edge)), self.y())
        self.render_canvas(now)
        self.update()

    def frame_name(self, now):
        if self.state == 'walk':
            return 'walk1' if int((now - self.started) * 5) % 2 == 0 else 'walk2'
        if self.state in ('happy', 'wave', 'sleep', 'jump'):
            return self.state
        return 'blink' if now < self.blink_until else 'idle'

    def draw_seals(self, painter, now, lift):
        # 在人物两侧绘制冰符，按窗口尺寸等比缩放。入睡时收起符箓。
        if self.state == 'sleep':
            return
        painter.save()
        painter.translate(self.size_px * 0.03, 66 - lift + self.size_px * 0.12)
        painter.scale(self.size_px * 0.94 / 260, self.size_px * 0.88 / 260)
        active = self.state in ('jump', 'happy', 'wave')
        phase = now * 1.4
        rune = QPainterPath()
        rune.moveTo(0, -11)
        for x, y in [(-4, -6), (4, -6), (0, -11), (0, 6), (-3, 10)]:
            rune.lineTo(x, y)
        rune.moveTo(-5, 2)
        rune.lineTo(5, -2)
        rune.lineTo(3, 7)
        for index in range(3 if active else 1):
            angle = phase + index * 2.1
            painter.save()
            painter.translate(19 if index != 1 else 239, 66 + index * 73 + 10 * math.sin(angle))
            painter.rotate(-13 + 12 * math.cos(angle))
            painter.setOpacity(0.82 + 0.15 * math.sin(angle))
            painter.setPen(QPen(QColor('#d4fbff'), 1.2))
            painter.setBrush(QColor(56, 138, 209, 205))
            painter.drawRoundedRect(QRectF(-9, -17, 18, 34), 2, 2)
            painter.setPen(QPen(QColor('#f5ffff'), 1.6))
            painter.drawPath(rune)
            painter.restore()
        # 冰晶沿两侧上升，在起止位置淡入淡出。
        for index in range(14 if active else 7):
            progress = (now * (0.48 if active else 0.19) + index * 0.381966) % 1
            edge = 16 + 17 * math.sin(phase + index) + 10
            painter.save()
            painter.translate(edge if index % 2 else 260 - edge, 244 - 215 * progress)
            painter.setOpacity(math.sin(math.pi * progress))
            painter.rotate(45)
            painter.setPen(QPen(QColor('#72ccff'), 1))
            painter.setBrush(QColor('#ecffff'))
            painter.drawRect(QRectF(-2, -2, 4, 4))
            painter.restore()
        painter.restore()

    def draw_character(self, painter, sprite, lift):
        # 以脚底为锚点。头部等比缩小，肩部以下收短，卧姿和腾空姿势保持原比例。
        size = self.size_px
        bottom = 66 + size - lift
        if self.state in ('sleep', 'jump'):
            side = size * (0.94 if self.state == 'sleep' else 0.88)
            target = QRectF((size - side) / 2, bottom - side, side, side)
            painter.drawPixmap(target, sprite, QRectF(sprite.rect()))
            return

        width = size * 0.94
        left = (size - width) / 2
        shoulder = round(sprite.height() * 0.51)
        head_height = width * shoulder / sprite.height()
        top = bottom - size * 0.88
        split = round(top + head_height)
        head = QRectF(0, 0, sprite.width(), shoulder)
        body = QRectF(0, shoulder, sprite.width(), sprite.height() - shoulder)
        painter.drawPixmap(QRectF(left, split - head_height, width, head_height), sprite, head)
        painter.drawPixmap(QRectF(left, split, width, bottom - split), sprite, body)

    def render_canvas(self, now):
        self.canvas = QImage(self.size(), QImage.Format_ARGB32_Premultiplied)
        self.canvas.fill(Qt.transparent)
        painter = QPainter(self.canvas)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        elapsed = now - self.started
        lift = 0
        if self.state == 'jump':
            lift = min(60, 48 * self.size_px / 260) * math.sin(math.pi * min(1, elapsed / 0.9))
        elif self.state == 'walk':
            lift = self.size_px * 0.025 * abs(math.sin(elapsed * 5 * math.pi))
        elif self.state != 'sleep':
            lift = 1.8 * math.sin(now * 2.5)
        self.draw_seals(painter, now, lift)
        sprite = self.frames[self.frame_name(now)]
        if self.state == 'walk' and self.direction < 0:
            sprite = QPixmap.fromImage(sprite.toImage().mirrored(True, False))
        self.draw_character(painter, sprite, lift)
        if self.bubble and now < self.bubble_until:
            painter.setPen(QColor('#8fc9df'))
            painter.setBrush(QColor(250, 248, 255, 240))
            painter.drawRoundedRect(QRectF(5, 3, self.width() - 10, 53), 14, 14)
            painter.setPen(QColor('#354e73'))
            painter.setFont(QFont('Noto Sans CJK SC', 10))
            painter.drawText(QRect(14, 7, self.width() - 28, 45), Qt.AlignCenter | Qt.TextWordWrap, self.bubble)
        painter.end()
        # Updating the X11 input shape every animation frame disrupts keyboard focus.
        mask_size = (self.width(), self.height())
        if getattr(self, '_input_mask_size', None) != mask_size:
            self.setMask(QRegion(self.rect()))
            self._input_mask_size = mask_size

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.drawImage(0, 0, self.canvas)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_origin = (event.globalPos(), self.pos())
            self.drag_moved = False
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event):
        if self.drag_origin is not None:
            offset = event.globalPos() - self.drag_origin[0]
            if offset.manhattanLength() > QApplication.startDragDistance():
                self.drag_moved = True
            if self.drag_moved:
                self.move(self.drag_origin[1] + offset)
                self.clamp_position()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.drag_origin is not None:
            moved = self.drag_moved
            self.drag_origin = None
            self.unsetCursor()
            if moved:
                self.act('idle', 0)
            else:
                self.click_timer.start(QApplication.doubleClickInterval())

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.click_timer.stop()
            self.drag_origin = None
            self.act('jump', 0.9)

    def contextMenuEvent(self, event):
        self.menu().exec_(event.globalPos())

    def closeEvent(self, event):
        self.timer.stop()
        self.click_timer.stop()
        if self.shortcut:
            self.shortcut.close()
        if not self.test:
            for key, value in [('x', self.x()), ('y', self.y()), ('size', self.size_px), ('wander', self.wander)]:
                self.settings.setValue(key, value)
            self.settings.sync()
        if self.tray:
            self.tray.hide()
        event.accept()
        QApplication.quit()


def self_test(pet):
    from PyQt5.QtTest import QTest
    now = time.monotonic()
    for state in ['idle', 'wave', 'happy', 'walk', 'sleep', 'jump']:
        pet.act(state, 2)
        pet.render_canvas(now + 0.2)
        assert not pet.canvas.isNull()
        assert pet.canvas.pixelColor(0, pet.height() - 1).alpha() == 0
        assert not pet.mask().isEmpty()
    pet.act('walk', 2)
    assert pet.frame_name(pet.started) == 'walk1'
    assert pet.frame_name(pet.started + 0.25) == 'walk2'
    pet.move(-100000, -100000)
    pet.clamp_position()
    assert pet.area().contains(pet.geometry().topLeft())
    pet.toggle_sleep()
    assert pet.state == 'sleep'
    pet.toggle_sleep()
    assert pet.state == 'wave'
    pet.act('idle', 0)
    QTest.mouseDClick(pet, Qt.LeftButton, pos=QPoint(pet.width() // 2, pet.height() // 2))
    assert pet.state == 'jump'
    pet.home()
    pet.bubble_until = 0
    pet.act('idle', 0)
    pet.render_canvas(time.monotonic())
    assert pet.canvas.save(str(ROOT / 'preview.png'))
    print('PASS: 8 assets, transparent render, state transitions, gait, screen bounds, sleep/wake, double-click jump')
    pet.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--self-test', action='store_true')
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--toggle', action='store_const', const='toggle', dest='command', help='切换桌宠显示与隐藏')
    commands.add_argument('--show', action='store_const', const='show', dest='command', help='显示桌宠')
    commands.add_argument('--hide', action='store_const', const='hide', dest='command', help='隐藏桌宠')
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    app.setApplicationName('申鹤桌宠')
    app.setDesktopFileName('shenhe-desktop-pet')
    app.setQuitOnLastWindowClosed(False)
    lock = None
    if not args.self_test:
        cache = Path(QStandardPaths.writableLocation(QStandardPaths.CacheLocation))
        cache.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(cache / 'shenhe.lock'))
        if not lock.tryLock(100):
            if send_control(args.command or 'toggle'):
                return 0
            print('桌宠正在启动或为旧版本，请稍后重试；旧版本需重启一次。', file=sys.stderr)
            return 1
    pet = Pet(test=args.self_test)
    if not args.self_test:
        pet.control = VisibilityControl(pet)
    app.setWindowIcon(QIcon(str(ROOT / 'assets' / 'shenhe-portrait-v2.png')))
    if args.command != 'hide':
        pet.show_pet()
    else:
        pet.hide_pet()
    if args.self_test:
        QTimer.singleShot(100, lambda: self_test(pet))
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
