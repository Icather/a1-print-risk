"""Depth-tested 3D review. Pick IDs refer to source segments or STL triangles."""

import math

import moderngl as gl
import numpy as np
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .annotations import MAX_DABS, MAX_MARKS
from .geometry import LOD

_TRANSFORM = """
uniform vec3 center, axis_x, axis_y, front;
uniform vec2 scale;
uniform float depth_scale;
vec4 project(vec3 p) {
    vec3 q=p-center;
    return vec4(dot(q,axis_x)*scale.x,dot(q,axis_y)*scale.y,-dot(q,front)*depth_scale,1.);
}
"""
_VERTEX = (
    "#version 330\n"
    + _TRANSFORM
    + """
in vec3 pos;
out vec3 point;
flat out uint pid;
uniform int unit_size, stride, start;
void main(){
    gl_Position=project(pos);
    point=pos;
    pid=uint(start+gl_VertexID/unit_size*stride+1);
}
"""
)
_FRAGMENT = """#version 330
flat in uint pid;
in vec3 point;
layout(location=0) out vec4 color;
layout(location=1) out uint pick;
uniform int style;
uniform float base, span;
void main(){
    vec3 c;
    if (style==0) {
        vec3 n=normalize(cross(dFdx(point),dFdy(point)));
        float light=abs(dot(n,normalize(vec3(-.35,.5,.85))));
        c=vec3(.38,.78,.74)*(.43+.67*light);
    } else if (style==1) {
        c=mix(vec3(.16,.38,.45),vec3(.42,.72,.79),clamp((point.z-base)/span,0.,1.));
    } else c=vec3(.38,.96,.74);
    color=vec4(c,1.);
    pick=pid;
}
"""
_DOT = (
    "#version 330\n"
    + _TRANSFORM
    + """
in vec3 pos;
in float mm;
uniform float pixels;
void main(){
    gl_Position=project(pos);
    gl_Position.z-=0.00035;
    gl_PointSize=clamp(mm*pixels,2.5,140.);
}
"""
)
_CIRCLE = """#version 330
out vec4 color;
void main(){
    if(distance(gl_PointCoord,vec2(.5))>.5)discard;
    color=vec4(1.,.28,.12,1.);
}
"""
_context = None


def context():
    global _context
    if _context is None:
        _context = gl.create_standalone_context(require=330)
    return _context


class Scene:
    def __init__(self, geo):
        self.ctx = context()
        self.geo = geo
        self.stride = math.ceil(len(geo.data) / LOD) if geo.layers else 1
        self.size = self.slice = None
        self.targets, self.active, self.assets = [], [], []
        with self.ctx:
            self.solid = self.ctx.program(
                vertex_shader=_VERTEX, fragment_shader=_FRAGMENT
            )
            self.dot = self.ctx.program(vertex_shader=_DOT, fragment_shader=_CIRCLE)
            self.assets.extend((self.solid, self.dot))
            self.base = self.array(
                np.ascontiguousarray(geo.data[:: self.stride]), self.assets
            )
            self.ink = self.ctx.buffer(reserve=MAX_DABS * 16, dynamic=True)
            self.ink_array = self.ctx.vertex_array(
                self.dot, [(self.ink, "3f 1f", "pos", "mm")]
            )
            self.assets.extend((self.ink, self.ink_array))

    @staticmethod
    def free(resources):
        while resources:
            resources.pop().release()

    def close(self):
        with self.ctx:
            for r in (self.targets, self.active, self.assets):
                self.free(r)

    def array(self, data, group):
        buf = self.ctx.buffer(data)
        vao = self.ctx.vertex_array(self.solid, [(buf, "3f", "pos")])
        group.extend((buf, vao))
        return vao

    def resize(self, size):
        if self.size == size:
            return
        self.free(self.targets)
        ctx = self.ctx
        color = ctx.texture(size, 4)
        self.ids = ctx.texture(size, 1, dtype="u4")
        depth = ctx.depth_renderbuffer(size)
        self.main = ctx.framebuffer([color, self.ids], depth)
        self.overlay = ctx.framebuffer([color], depth)
        self.targets = [color, self.ids, depth, self.main, self.overlay]
        self.size = size

    def render(self, size, center, axes, pixels, layer, only, strokes):
        w, h = size
        ctx, g = self.ctx, self.geo
        span = max(0.001, float(np.linalg.norm(g.bounds[1] - g.bounds[0])))
        with ctx:
            self.resize(size)
            self.main.use()
            self.main.clear(0.0, 0.0, 0.0, 0.0, depth=1.0)
            ctx.enable_only(gl.DEPTH_TEST | gl.PROGRAM_POINT_SIZE)
            ctx.depth_func = "<="
            for p in (self.solid, self.dot):
                p["center"].value = tuple(center)
                p["axis_x"].value, p["axis_y"].value, p["front"].value = map(
                    tuple, axes
                )
                p["scale"].value = 2 * pixels / w, 2 * pixels / h
                p["depth_scale"].value = 1.0 / span
            prog = self.solid
            prog["unit_size"].value = 2 if g.layers else 3
            prog["base"].value = float(g.bounds[0, 2])
            prog["span"].value = max(0.001, float(g.bounds[1, 2] - g.bounds[0, 2]))
            prog["start"].value = 0
            prog["stride"].value = self.stride
            if not g.layers:
                prog["style"].value = 0
                self.base.render(gl.TRIANGLES)
            else:
                start, end = g.span(layer)
                if not only and start:
                    prog["style"].value = 1
                    self.base.render(
                        gl.LINES, vertices=2 * math.ceil(start / self.stride)
                    )
                if end > start:
                    prog["style"].value = 2
                    prog["stride"].value = 1
                    if self.stride == 1:
                        self.base.render(
                            gl.LINES, vertices=(end - start) * 2, first=start * 2
                        )
                    else:
                        if self.slice != layer:
                            self.free(self.active)
                            self.current = self.array(g.data[start:end], self.active)
                            self.slice = layer
                        prog["start"].value = start
                        self.current.render(gl.LINES)
            if strokes:
                points = [
                    (*pt, s["diameter"])
                    for s in strokes
                    if not g.layers
                    or s["layer"] == layer
                    or (not only and s["layer"] < layer)
                    for pt in s["points"]
                ]
                if points:
                    self.overlay.use()
                    self.dot["pixels"].value = pixels
                    self.ink.write(np.asarray(points, dtype="f4"))
                    self.ink_array.render(gl.POINTS, vertices=len(points))
            data = self.overlay.read(components=4, alignment=1)
            return QImage(data, w, h, w * 4, QImage.Format_RGBA8888).copy()

    def id_map(self):
        with self.ctx:
            return np.frombuffer(self.ids.read(), dtype=np.uint32).reshape(
                self.size[::-1]
            )


class ModelView(QWidget):
    changed = Signal()
    pressed = Signal()
    notice = Signal(str)

    def __init__(self):
        super().__init__()
        self.scene = self.geo = None
        self.image = self.pick = self.cursor_pos = None
        self.last = self.stroke = self.drag = None
        self.strokes = []
        self.other_marks = self.other_dabs = 0
        self.layer, self.only = 1, False
        self.diameter = 2.0
        self.message = "选择本盘 STL 或切片文件"
        self.setMinimumSize(210, 180)
        self.setMouseTracking(True)
        self.set_painting(False)
        self.setFocusPolicy(Qt.StrongFocus)

    def reset(self):
        if self.scene:
            self.scene.close()
        self.scene = self.geo = self.image = self.pick = None
        self.drag = self.last = self.stroke = self.cursor_pos = None
        self.set_painting(self.painting)

    def load(self, geo, strokes):
        scene = Scene(geo)
        self.reset()
        self.scene, self.geo = scene, geo
        self.layer = geo.layers or 1
        self.strokes = strokes
        self.stroke = None
        self.only = False
        self.fit()

    def fit(self):
        if self.only:
            self.set_view(0, 90)
        else:
            self.set_view(-32, 39)

    def set_view(self, azimuth, elevation):
        if self.geo is None:
            return
        yaw, pitch = math.radians(azimuth), math.radians(elevation)
        cy, sy = math.cos(yaw), math.sin(yaw)
        cp, sp = math.cos(pitch), math.sin(pitch)
        self.axes = np.array(
            [[cy, sy, 0], [sy * sp, -cy * sp, -cp], [sy * cp, -cy * cp, sp]]
        )
        # Keep magnification fixed during rotation, even when turning a thin part edge-on.
        self.extent = np.abs(self.axes[:2]) @ (self.geo.bounds[1] - self.geo.bounds[0])
        self.zoom = 1.0
        self.shift = np.zeros(2)
        self.invalidate()

    def rotate(self, dx, dy):
        distance = math.hypot(dx, dy)
        if not distance:
            return
        # Rotate in the plane of the drag and the screen normal. No pole limits.
        u, v = dx / distance, dy / distance
        angle = math.pi * distance / max(180, min(self.width(), self.height()))
        s, c = math.sin(angle), math.cos(angle)
        d = c - 1
        self.axes = np.array([
            [1 + d*u*u, d*u*v, s*u],
            [d*u*v, 1 + d*v*v, s*v],
            [-s*u, -s*v, c],
        ]) @ self.axes
        self.invalidate()

    def set_painting(self, painting):
        self.painting = painting
        self.setCursor(Qt.CrossCursor if painting else Qt.OpenHandCursor)
        self.update()

    def invalidate(self):
        self.pick = self.image = None
        self.update()

    def change_layer(self, layer):
        if (
            self.geo
            and self.geo.layers
            and 1 <= layer <= self.geo.layers
            and layer != self.layer
        ):
            self.layer = layer
            self.stroke = None
            self.invalidate()

    def frame(self):
        w, h = self.width(), self.height()
        if self.image is not None and self.image.size() == self.size():
            return
        extent = self.extent
        self.pixels = float(
            0.88 * min(w / max(extent[0], 0.1), h / max(extent[1], 0.1)) * self.zoom
        )
        pivot = self.geo.bounds.mean(0)
        if self.only and self.geo.layers:
            height = self.geo.heights[self.layer - 1]
            if height is not None:
                pivot[2] = height
        self.center = pivot - self.shift @ self.axes[:2] / self.pixels
        self.image = self.scene.render(
            (w, h),
            self.center,
            self.axes,
            self.pixels,
            self.layer,
            self.only,
            self.strokes,
        )

    def resizeEvent(self, event):
        self.invalidate()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#12282e"))
        if self.scene:
            try:
                self.frame()
                p.drawImage(0, 0, self.image)
                if self.painting and self.drag in (None, "paint") and self.cursor_pos is not None:
                    p.setPen(QPen(QColor("#ff9f70"), 1.5))
                    r = min(70.0, max(2.0, self.diameter * self.pixels / 2))
                    p.drawEllipse(self.cursor_pos, r, r)
                p.setPen(QColor("#92cec4"))
                title = f"第 {self.layer} 层" if self.geo.layers else "STL  ·  毫米"
                action = "左键涂画" if self.painting else "左键旋转"
                p.drawText(12, 21, f"{title}  ·  {action}")
                self.draw_axes(p)
            except Exception as exc:  # noqa: BLE001 - keep Qt's paint handler safe on driver failure
                self.message = "三维绘制失败，仍可按视频填报"
                self.notice.emit(type(exc).__name__ + " · " + self.message)
                self.reset()
        if not self.scene:
            p.setPen(QColor("#c4dada"))
            p.drawText(
                self.rect().adjusted(12, 12, -12, -12),
                Qt.AlignCenter | Qt.TextWordWrap,
                self.message,
            )
        p.end()

    def draw_axes(self, p):
        origin = QPointF(41, self.height() - 41)
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        for i in np.argsort(self.axes[2]):
            direction = QPointF(*self.axes[:2, i])
            if direction.manhattanLength() < 0.15:
                continue
            p.setPen(QPen(QColor(("#ff967e", "#7ee3b0", "#8dc4ff")[i]), 2))
            p.drawLine(origin, origin + direction * 22)
            p.drawText(origin + direction * 30 + QPointF(-4, 5), "XYZ"[i])
        p.restore()

    def hit(self, pos):
        if not self.scene:
            return None
        if self.pick is None:
            self.frame()
            self.pick = self.scene.id_map()
        w, h = self.width(), self.height()
        x, y = int(pos.x()), int(pos.y())
        if not (0 <= x < w and 0 <= y < h):
            return None
        if not self.pick[y, x]:
            r = 4 if self.geo.layers else 1
            x0, y0 = max(0, x - r), max(0, y - r)
            yy, xx = np.nonzero(self.pick[y0 : y + r + 1, x0 : x + r + 1])
            if not len(xx):
                return None
            best = np.argmin((xx + x0 - x) ** 2 + (yy + y0 - y) ** 2)
            x, y = int(xx[best] + x0), int(yy[best] + y0)
        idx = int(self.pick[y, x]) - 1
        if not 0 <= idx < len(self.geo.data):
            return None
        layer = self.geo.layer_of(idx)
        if self.geo.layers and (
            layer > self.layer or self.only and layer != self.layer
        ):
            return None
        vertices = self.geo.data[idx].astype(float)
        proj = (vertices - self.center) @ self.axes[:2].T * self.pixels
        target = np.array([x + 0.5 - w / 2, y + 0.5 - h / 2]) - proj[0]
        if layer:
            vector = proj[1] - proj[0]
            t = np.clip(target @ vector / max(1e-12, vector @ vector), 0.0, 1.0)
            world = vertices[0] + t * (vertices[1] - vertices[0])
        else:
            try:
                factors = np.linalg.solve((proj[1:] - proj[0]).T, target)
            except np.linalg.LinAlgError:
                return None
            world = vertices[0] + factors @ (vertices[1:] - vertices[0])
        return layer, world.round(4).tolist()

    def dab(self, pos):
        result = self.hit(pos)
        if result is None:
            return
        layer, pt = result
        if self.dot_count >= MAX_DABS:
            self.notice.emit("已达笔迹点数上限，请先撤销或清空")
            return
        if not self.stroke or layer != self.stroke["layer"]:
            if len(self.strokes) + self.other_marks >= MAX_MARKS:
                self.notice.emit("已达笔数上限，请先撤销或清空")
                return
            self.stroke = {"layer": layer, "diameter": self.diameter, "points": []}
            self.strokes.append(self.stroke)
        if not self.stroke["points"] or self.stroke["points"][-1] != pt:
            self.stroke["points"].append(pt)
            self.dot_count += 1
            self.image = None
            self.update()

    def mousePressEvent(self, e):
        if not self.scene or self.drag:
            return
        if e.button() == Qt.LeftButton:
            self.drag = "paint" if self.painting else "rotate"
        elif e.button() == Qt.RightButton:
            self.drag = "rotate"
        elif e.button() == Qt.MiddleButton:
            self.drag = "pan"
        else:
            return
        self.drag_button = e.button()
        self.pressed.emit()
        self.last = e.position()
        self.stroke = None
        if self.drag == "paint":
            self.dot_count = self.other_dabs + sum(len(s["points"]) for s in self.strokes)
            self.dab(self.last)
        else:
            self.setCursor(Qt.ClosedHandCursor if self.drag == "rotate" else Qt.SizeAllCursor)
            self.update()

    def mouseMoveEvent(self, e):
        if not self.scene:
            return
        pos = e.position()
        self.cursor_pos = pos
        if self.last is not None:
            diff = pos - self.last
            if self.drag == "rotate":
                self.rotate(diff.x(), diff.y())
            elif self.drag == "pan":
                self.shift += [diff.x(), diff.y()]
                self.invalidate()
            elif self.drag == "paint":
                steps = min(
                    160,
                    max(
                        1,
                        math.ceil(
                            diff.manhattanLength()
                            / max(1.5, self.pixels * self.diameter * 0.32)
                        ),
                    ),
                )
                for i in range(1, steps + 1):
                    self.dab(self.last + diff * (i / steps))
            self.last = pos
        self.update()

    def mouseReleaseEvent(self, e):
        if not self.drag or e.button() != self.drag_button:
            return
        self.last = self.drag = None
        self.set_painting(self.painting)
        if self.stroke:
            self.changed.emit()
        self.stroke = None

    def leaveEvent(self, event):
        self.cursor_pos = None
        self.update()

    def wheelEvent(self, e):
        if not self.scene:
            return
        prev = self.zoom
        self.zoom = min(25.0, max(0.3, self.zoom * 1.16 ** (e.angleDelta().y() / 120)))
        pos = np.array(
            [e.position().x() - self.width() / 2, e.position().y() - self.height() / 2]
        )
        self.shift = pos + (self.shift - pos) * self.zoom / prev
        self.invalidate()
        e.accept()

    def erase(self, clear=False):
        for i in range(len(self.strokes) - 1, -1, -1):
            layer = self.strokes[i]["layer"]
            if self.geo.layers and (
                layer > self.layer or (self.only or clear) and layer != self.layer
            ):
                continue
            del self.strokes[i]
            if not clear:
                break
        self.image = None
        self.changed.emit()
        self.update()
