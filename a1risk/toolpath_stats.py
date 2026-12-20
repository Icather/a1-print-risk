"""Local, pre-print aggregates for annotated Bambu slicer toolpaths.

Areas use a 0.25 mm cell-centre raster of swept circular line widths. It
approximates bead footprints, not actual melt/contact geometry. Layer motion
time uses commanded feed, without acceleration or firmware waiting. No raw
positions, object labels, layer vectors or file metadata leave extract().
"""
from collections import defaultdict
from math import acos, atan2, ceil, cos, floor, hypot, isfinite, pi, sin, sqrt
import re

GRID = 0.25
ORIGIN = -512.0
LIMIT = 512.0
SHORT_LAYER_SECONDS = 10.0
PARAMS = re.compile(rb"([XYZEFRIJSP])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))")
MODEL = {b"outer wall", b"inner wall", b"sparse infill", b"internal solid infill",
         b"top surface", b"bottom surface", b"gap infill", b"overhang wall",
         b"overhang perimeter", b"bridge", b"internal bridge", b"floating vertical shell",
         b"ironing", b"external perimeter", b"perimeter", b"solid infill", b"top solid infill",
         b"wall-outer", b"wall-inner", b"fill", b"skin", b"gap fill", b"bridge infill"}
KEYS = frozenset({
    "toolpath_layer_count", "model_extrusion_length_mm", "support_extrusion_length_mm",
    "adhesion_extrusion_length_mm", "bridge_extrusion_fraction", "overhang_extrusion_fraction",
    "support_extrusion_fraction", "max_bridge_run_mm", "model_height_mm",
    "first_layer_model_area_mm2", "first_layer_support_area_mm2", "first_layer_adhesion_area_mm2",
    "first_layer_model_island_count", "first_layer_min_model_island_area_mm2",
    "max_first_layer_island_slenderness_proxy",
    "first_layer_largest_island_slenderness", "max_object_slenderness",
    "min_object_centroid_support_margin", "min_object_first_layer_area_mm2",
    "p10_object_first_layer_area_mm2", "model_unsupported_area_fraction",
    "support_model_contact_area_sum_mm2", "support_root_to_model_contact_ratio",
    "layer_motion_seconds_p10", "layer_motion_seconds_p50", "layer_motion_seconds_p90",
    "short_layer_fraction", "mean_extrusion_speed_mm_s", "mean_model_fan_fraction",
    *(f"{name}_{band}" for band in ("low", "middle", "high") for name in
      ("layer_motion_seconds_p10", "short_layer_fraction", "mean_extrusion_speed_mm_s", "mean_model_fan_fraction")),
})


def _feature(value):
    value = value.strip().lower()
    if value.startswith((b"support", b"raft")):
        return "support", False, False
    if value.startswith((b"skirt", b"brim")):
        return "adhesion", False, False
    if value in MODEL or value.startswith((b"overhang", b"bridge", b"internal bridge")):
        return "model", b"bridge" in value, b"overhang" in value
    return None, False, False


def _arc(x0, y0, x1, y1, params, clockwise):
    """Return polyline points for an XY arc, or None for an unsupported arc."""
    dx, dy = x1 - x0, y1 - y0
    if b"I" in params or b"J" in params:
        cx, cy = x0 + params.get(b"I", 0), y0 + params.get(b"J", 0)
    elif b"R" in params:
        radius = abs(params[b"R"])
        chord = hypot(dx, dy)
        if not chord or chord > radius * 2 + 1e-6:
            return None
        offset = sqrt(max(0, radius * radius - chord * chord / 4))
        if clockwise == (params[b"R"] > 0):
            offset = -offset
        cx = (x0 + x1) / 2 - dy / chord * offset
        cy = (y0 + y1) / 2 + dx / chord * offset
    else:
        return None
    radius = hypot(x0 - cx, y0 - cy)
    if radius <= 1e-6 or abs(hypot(x1 - cx, y1 - cy) - radius) > max(0.05, radius * 0.01):
        return None
    start, end = atan2(y0 - cy, x0 - cx), atan2(y1 - cy, x1 - cx)
    sweep = (start - end) % (2*pi) if clockwise else (end - start) % (2*pi)
    if sweep < 1e-9:
        sweep = 2*pi
    direction = -1 if clockwise else 1
    step = 2 * acos(max(-1, 1 - min(0.025 / radius, 2)))
    if step <= 0:
        return None
    count = max(1, ceil(sweep / min(step, pi / 4)))
    if count > 10000:
        return None
    points = [(x0, y0)]
    for i in range(1, count):
        angle = start + direction * sweep * i / count
        points.append((cx + radius * cos(angle), cy + radius * sin(angle)))
    points.append((x1, y1))
    return points, radius * sweep


def _sweep(rows, x0, y0, x1, y1, width):
    """Union a capsule, one bit per covered XY cell centre."""
    r = width / 2
    dx, dy = x1-x0, y1-y0
    length = hypot(dx, dy)
    if not length:
        return
    if min(x0, x1, y0, y1) - r < ORIGIN or max(x0, x1, y0, y1) + r > LIMIT:
        raise ValueError("toolpath outside supported raster")
    length2 = length * length
    first = ceil((min(y0, y1)-r-ORIGIN)/GRID - 0.5)
    last = floor((max(y0, y1)+r-ORIGIN)/GRID - 0.5)
    for iy in range(first, last+1):
        y = ORIGIN + (iy+0.5)*GRID
        low, high = float("inf"), -float("inf")
        d = y - y0
        if abs(d) <= r:
            w = sqrt(max(0, r*r-d*d))
            low, high = x0-w, x0+w
        d = y - y1
        if abs(d) <= r:
            w = sqrt(max(0, r*r-d*d))
            low, high = min(low, x1-w), max(high, x1+w)
        # Intersect the oriented rectangle between the two endpoint discs.
        dy0 = y-y0
        left, right = -float("inf"), float("inf")
        if abs(dy) > 1e-12:
            a = x0+(dx*dy0-r*length)/dy
            b = x0+(dx*dy0+r*length)/dy
            left, right = min(a,b), max(a,b)
        elif abs(dy0) > r:
            continue
        if abs(dx) > 1e-12:
            a = x0-dy*dy0/dx
            b = a+length2/dx
            left, right = max(left,min(a,b)), min(right,max(a,b))
        elif not 0 <= dy*dy0 <= length2:
            left, right = 1, 0
        if left <= right:
            low, high = min(low,left), max(high,right)
        if low <= high:
            start = ceil((low-ORIGIN)/GRID-0.5)
            end = floor((high-ORIGIN)/GRID-0.5)
            if start <= end:
                rows[iy] = rows.get(iy, 0) | (((1 << (end-start+1))-1) << start)


def _area(rows):
    return sum(row.bit_count() for row in rows.values()) * GRID**2


def _quantile(values, q):
    values = sorted(values)
    index = (len(values)-1)*q
    low, high = floor(index), ceil(index)
    return values[low]+(values[high]-values[low])*(index-low)


def _row_runs(bits):
    while bits:
        start = (bits & -bits).bit_length()-1
        tail = bits >> start
        width = (tail ^ (tail+1)).bit_length()-1
        end = start+width-1
        bits ^= ((1 << width)-1) << start
        yield start, end


def _island_areas(rows):
    # Four-connected occupied cells. Merge runs in successive raster rows.
    parents, counts = [], []
    def root(n):
        while parents[n] != n:
            parents[n] = parents[parents[n]]
            n = parents[n]
        return n
    previous, previous_y = [], None
    for y, bits in sorted(rows.items()):
        if previous_y is None or y != previous_y+1:
            previous = []
        current = []
        left = 0
        for a,b in _row_runs(bits):
            n=len(parents)
            parents.append(n)
            counts.append(b-a+1)
            current.append((a,b,n))
            while left < len(previous) and previous[left][1] < a:
                left += 1
            p=left
            while p < len(previous) and previous[p][0] <= b:
                r1,r2=root(n),root(previous[p][2])
                if r1 != r2:
                    parents[r2]=r1
                    counts[r1]+=counts[r2]
                p += 1
        previous,previous_y=current,y
    return [counts[i]*GRID**2 for i,p in enumerate(parents) if i==p]


def _support_margin(rows, center):
    """Signed distance to convex hull of first-layer bead cells / sqrt(area)."""
    points = set()
    for y,bits in rows.items():
        a=(bits & -bits).bit_length()-1
        b=bits.bit_length()
        for x in (a,b):
            for iy in (y,y+1):
                points.add((ORIGIN+x*GRID,ORIGIN+iy*GRID))
    def cross(a,b,c):
        return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
    hull=[]
    for part in (sorted(points), sorted(points, reverse=True)):
        chain=[]
        for p in part:
            while len(chain)>=2 and cross(chain[-2],chain[-1],p)<=0:
                chain.pop()
            chain.append(p)
        hull.extend(chain[:-1])
    margin=min(cross(a,b,center)/hypot(b[0]-a[0],b[1]-a[1])
               for a,b in zip(hull,hull[1:]+hull[:1]))
    return margin/sqrt(_area(rows))


class _Layer:
    def __init__(self):
        self.rows = {c: {} for c in ("model", "support", "adhesion")}
        self.z = None
        self.motion = self.length = self.speed_sum = self.fan_sum = self.fan_length = 0.0
        self.speed_length = 0.0
        self.extruded = False
        self.geometry_ok = True


class _Object:
    def __init__(self):
        self.base = {}
        self.weight = self.x = self.y = 0.0
        self.height = 0.0
        self.weight_complete = True


def extract(stream):
    """Extract only whitelisted numeric aggregates from a binary line iterator.

    G-code without recognized feature/layer annotations returns an empty mapping.
    Geometry-dependent fields are omitted when path width or arc geometry is
    unavailable; object-derived fields require explicit object labels and all
    model extrusion to be labelled. Standard XY arcs use I/J or R. Firmware
    macros and non-XY arcs are not interpreted. Sequential printing with Z
    resets does not produce first-layer or adjacent-layer geometry totals.
    Unsupported area means raster
    cells on model layer N not covered by model or support on layer N-1.
    """
    layer = _Layer()
    layers = []
    first = None
    previous = None
    unsupported = upper_area = contact = 0.0
    geometry_ok = True
    first_geometry_ok = False
    previous_geometry_ok = False
    lengths = defaultdict(float)
    result = {}
    object_id = None
    objects = defaultdict(_Object)
    missing_object = False
    z = x = y = e = debt = 0.0
    offsets = {b"X":0.0, b"Y":0.0, b"Z":0.0}
    relative = False
    extruder_relative = None
    active = False
    wipe = False
    feature = None
    bridge = overhang = False
    width = None
    layer_height = None
    fan = None
    feed = 0.0
    speed_scale = 1.0
    bridge_length = overhang_length = bridge_run = bridge_max = 0.0
    max_z = None
    plane = b"G17"

    def flush_layer():
        nonlocal first, previous, unsupported, upper_area, contact, first_geometry_ok, previous_geometry_ok, geometry_ok
        if not layer.extruded:
            return
        layers.append((layer.z, layer.motion, layer.length, layer.speed_sum,
                       layer.speed_length, layer.fan_sum, layer.fan_length))
        if first is None:
            first=layer.rows
            first_geometry_ok=layer.geometry_ok
        if previous is not None and previous_geometry_ok and layer.geometry_ok:
            for iy,bits in layer.rows["model"].items():
                support_bits=previous["support"].get(iy,0)
                model_bits=previous["model"].get(iy,0)
                upper_area += bits.bit_count()
                unsupported += (bits & ~(support_bits|model_bits)).bit_count()
                contact += (bits & support_bits & ~model_bits).bit_count()
        previous=layer.rows
        previous_geometry_ok=layer.geometry_ok
        geometry_ok=geometry_ok and layer.geometry_ok

    for raw in stream:
        raw=raw.strip()
        if not raw:
            continue
        if raw.startswith(b";"):
            comment=raw[1:].strip()
            if comment in (b"CHANGE_LAYER", b"LAYER_CHANGE") or comment.startswith(b"LAYER:"):
                flush_layer()
                layer=_Layer()
                active=True
                feature=None
                bridge_run=0.0
                wipe=False
            elif comment.startswith((b"FEATURE:",b"TYPE:")):
                new_feature,new_bridge,new_overhang=_feature(comment.split(b":",1)[1])
                if not new_bridge or not bridge:
                    bridge_run=0.0
                feature,bridge,overhang=new_feature,new_bridge,new_overhang
            elif comment.startswith((b"LINE_WIDTH:",b"WIDTH:")):
                try:
                    width=float(comment.split(b":",1)[1])
                    if not 0 < width <= 5:
                        width=None
                except ValueError:
                    width=None
            elif comment.startswith((b"Z_HEIGHT:",b"Z:")):
                try:
                    layer.z=float(comment.split(b":",1)[1])
                except ValueError:
                    layer.z=None
            elif comment.startswith((b"LAYER_HEIGHT:",b"HEIGHT:")):
                try:
                    layer_height=float(comment.split(b":",1)[1])
                    if not 0 < layer_height <= 5:
                        layer_height=None
                except ValueError:
                    layer_height=None
            elif comment == b"WIPE_START":
                wipe=True
                bridge_run=0.0
            elif comment == b"WIPE_END":
                wipe=False
            elif comment.startswith(b"start printing object,"):
                object_id=comment[len(b"start printing object,"):].strip()
            elif comment.startswith(b"stop printing object,"):
                object_id=None
            continue
        code=raw.split(b";",1)[0].split(None,1)
        op=code[0]
        if op in (b"G90",b"G91"):
            relative=op==b"G91"
            continue
        if op in (b"M82",b"M83"):
            extruder_relative=op==b"M83"
            continue
        if op in (b"G17",b"G18",b"G19"):
            plane=op
            continue
        if op not in (b"G0",b"G1",b"G2",b"G3",b"G92",b"M106",b"M107",b"M220"):
            continue
        args={k:float(v) for k,v in PARAMS.findall(code[1])} if len(code)>1 else {}
        if any(not isfinite(value) for value in args.values()):
            return {}
        if op==b"G92":
            for axis,position in ((b"X",x),(b"Y",y),(b"Z",z)):
                if axis in args:
                    offsets[axis]=position-args[axis]
            e=args.get(b"E",e)
            continue
        if op in (b"M106",b"M107"):
            if args.get(b"P",1)==1:
                fan=0.0 if op==b"M107" else min(255,max(0,args.get(b"S",255)))/255
            continue
        if op==b"M220":
            if 0 < args.get(b"S",0) <= 1000:
                speed_scale=args[b"S"]/100
            continue
        x0,y0,z0=x,y,z
        if relative:
            x,y,z=x+args.get(b"X",0),y+args.get(b"Y",0),z+args.get(b"Z",0)
        else:
            x,y,z=(args[k]+offsets[k] if k in args else v for k,v in ((b"X",x),(b"Y",y),(b"Z",z)))
        if extruder_relative if extruder_relative is not None else relative:
            delta=args.get(b"E",0)
            e+=delta
        else:
            new_e=args.get(b"E",e)
            delta=new_e-e
            e=new_e
        if b"F" in args:
            feed=args[b"F"]/60
        deposited=max(0,delta-debt)
        debt=max(0,debt-delta)
        if not active or feature is None or wipe:
            bridge_run=0.0
            continue
        speed=feed*speed_scale
        points=None
        length=hypot(x-x0,y-y0)
        if op in (b"G2",b"G3"):
            arc=_arc(x0,y0,x,y,args,op==b"G2") if plane==b"G17" else None
            if arc is None:
                if deposited>0:
                    return {}
                bridge_run=0.0
                continue
            points,length=arc
        distance=hypot(length,z-z0)
        if speed>0:
            layer.motion+=max(distance,abs(delta) if not distance else 0)/speed
        if deposited<=1e-9 or length<=1e-9:
            if distance>0 or delta<0:
                bridge_run=0.0
            continue
        fraction=min(1,deposited/delta)
        extruded_length=length*fraction
        layer.extruded=True
        if layer.z is None:
            layer.z=z
        lengths[feature]+=extruded_length
        layer.length+=extruded_length
        if speed>0:
            layer.speed_sum+=speed*extruded_length
            layer.speed_length+=extruded_length
        if feature=="model":
            if isfinite(layer.z):
                max_z=layer.z if max_z is None else max(max_z,layer.z)
            if fan is not None:
                layer.fan_sum+=fan*extruded_length
                layer.fan_length+=extruded_length
            if bridge:
                bridge_length+=extruded_length
                bridge_run+=extruded_length
                bridge_max=max(bridge_max,bridge_run)
            else:
                bridge_run=0.0
            if overhang:
                overhang_length+=extruded_length
            if object_id is None:
                missing_object=True
        if width is None:
            layer.geometry_ok=False
        if not layer.geometry_ok:
            continue
        obj=objects[object_id] if feature=="model" and object_id is not None else None
        if obj is not None:
            obj.height=max(obj.height,layer.z)
            obj.weight_complete=obj.weight_complete and layer_height is not None
        if points is None:
            points=((x0,y0),(x,y))
        poly_length=sum(hypot(b[0]-a[0],b[1]-a[1]) for a,b in zip(points,points[1:])) if len(points)>2 else length
        skip=poly_length*(1-fraction)
        for a,b in zip(points,points[1:]):
            segment=hypot(b[0]-a[0],b[1]-a[1])
            if segment<=skip:
                skip-=segment
                continue
            if skip:
                a=tuple(a[i]+(b[i]-a[i])*skip/segment for i in (0,1))
                segment-=skip
                skip=0.0
            try:
                _sweep(layer.rows[feature],*a,*b,width)
                if obj is not None and first is None:
                    _sweep(obj.base,*a,*b,width)
            except ValueError:
                layer.geometry_ok=False
                break
            if obj is not None and layer_height is not None:
                weight=segment*width*layer_height
                obj.weight+=weight
                obj.x+=(a[0]+b[0])/2*weight
                obj.y+=(a[1]+b[1])/2*weight
    flush_layer()
    model_length=lengths["model"]
    if not model_length or not layers:
        return {}
    result.update(toolpath_layer_count=len(layers),model_extrusion_length_mm=model_length,
                  support_extrusion_length_mm=lengths["support"],adhesion_extrusion_length_mm=lengths["adhesion"],
                  bridge_extrusion_fraction=bridge_length/model_length,overhang_extrusion_fraction=overhang_length/model_length,
                  support_extrusion_fraction=lengths["support"]/(model_length+lengths["support"]),max_bridge_run_mm=bridge_max)
    if max_z is not None and max_z>=0:
        result["model_height_mm"]=max_z
    def summarize(rows,suffix=""):
        if not rows:
            return
        times=[r[1] for r in rows]
        if all(t>0 for t in times):
            result["layer_motion_seconds_p10"+suffix]=_quantile(times,.10)
            if not suffix:
                result["layer_motion_seconds_p50"]=_quantile(times,.50)
                result["layer_motion_seconds_p90"]=_quantile(times,.90)
            result["short_layer_fraction"+suffix]=sum(t<SHORT_LAYER_SECONDS for t in times)/len(times)
        speed_count=sum(r[4] for r in rows)
        if speed_count:
            result["mean_extrusion_speed_mm_s"+suffix]=sum(r[3] for r in rows)/speed_count
        fan_count=sum(r[6] for r in rows)
        if fan_count:
            result["mean_model_fan_fraction"+suffix]=sum(r[5] for r in rows)/fan_count
    summarize(layers)
    z_values=[r[0] for r in layers if r[0] is not None and isfinite(r[0])]
    if len(z_values)==len(layers) and max(z_values)>min(z_values):
        low, span=min(z_values),max(z_values)-min(z_values)
        groups=[[],[],[]]
        for row in layers:
            groups[min(2,int(3*(row[0]-low)/span))].append(row)
        for name,rows in zip(("low","middle","high"),groups):
            summarize(rows,"_"+name)
    height_order_known=len(z_values)==len(layers)
    monotonic_layers=height_order_known and all(b>a for a,b in zip(z_values,z_values[1:]))
    if first_geometry_ok and first is not None and monotonic_layers:
        for category,rows in first.items():
            result[f"first_layer_{category}_area_mm2"]=_area(rows)
        islands=_island_areas(first["model"])
        if islands:
            result["first_layer_model_island_count"]=len(islands)
            result["first_layer_min_model_island_area_mm2"]=min(islands)
            if max_z is not None:
                result["first_layer_largest_island_slenderness"]=max_z/sqrt(max(islands))
                # Whole-plate height divided by the smallest contact island.
                # This is a conservative proxy when individual parts are unknown.
                result["max_first_layer_island_slenderness_proxy"]=max_z/sqrt(min(islands))
        if geometry_ok and upper_area:
            result["model_unsupported_area_fraction"]=unsupported/upper_area
            result["support_model_contact_area_sum_mm2"]=contact*GRID**2
        if geometry_ok and contact:
            result["support_root_to_model_contact_ratio"]=_area(first["support"])/(contact*GRID**2)
        if geometry_ok and objects and not missing_object and all(obj.base for obj in objects.values()):
            areas=[_area(obj.base) for obj in objects.values()]
            result["min_object_first_layer_area_mm2"]=min(areas)
            result["p10_object_first_layer_area_mm2"]=_quantile(areas,.10)
            result["max_object_slenderness"]=max(obj.height/sqrt(_area(obj.base)) for obj in objects.values())
            if all(obj.weight>0 and obj.weight_complete for obj in objects.values()):
                result["min_object_centroid_support_margin"]=min(
                    _support_margin(obj.base,(obj.x/obj.weight,obj.y/obj.weight)) for obj in objects.values())
    return {key:value for key,value in result.items() if key in KEYS and isfinite(value)}
