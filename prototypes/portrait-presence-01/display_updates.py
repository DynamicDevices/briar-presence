"""Reusable Rev-A RGB565 patch planning; no device, service or playback ownership.

Fixed 320x480 portrait geometry. Callers supply frames, clocks and transport.
Assisted-by: Briar.
"""
import math
import struct
from PIL import Image, ImageChops

WIDTH, HEIGHT = 320, 480


def command(code, x=0, y=0, ex=0, ey=0):
    return bytes((x >> 2, ((x & 3) << 6) | (y >> 4),
                  ((y & 15) << 4) | (ex >> 6),
                  ((ex & 63) << 2) | (ey >> 8), ey & 255, code))


def rgb565(image):
    pixels = bytearray()
    for r, g, b in image.convert('RGB').get_flattened_data():
        pixels.extend(struct.pack('<H', ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)))
    return pixels


def rim_tile(x, y, tile=4, angles=None, geometry=(160, 229, 139, 183)):
    """Conservative tile/ellipse intersection, including antialiased bar edges."""
    cx, cy, rx, ry = geometry
    left, right = (x-cx)/rx, (min(x+tile, WIDTH)-cx)/rx
    top, bottom = (y-cy)/ry, (min(y+tile, HEIGHT)-cy)/ry
    near_x = 0 if left <= 0 <= right else min(abs(left), abs(right))
    near_y = 0 if top <= 0 <= bottom else min(abs(top), abs(bottom))
    intersects = near_x**2+near_y**2 <= 1.02**2 and max(left**2,right**2)+max(top**2,bottom**2) >= .98**2
    if not intersects or angles is None:
        return intersects
    theta = math.atan2((y+tile/2-cy)/ry,(x+tile/2-cx)/rx)
    return any((angle-theta)%(2*math.pi)<=.78 or (theta-angle)%(2*math.pi)<=.08 for angle in angles)


def apply_region(shadow, region):
    (x, y, right, bottom), payload = region
    stride = (right-x)*2
    for row in range(y, bottom):
        offset = (row-y)*stride
        shadow[(row*WIDTH+x)*2:(row*WIDTH+right)*2] = payload[offset:offset+stride]


def bounded_regions(regions, maximum=5120, tile=8, extent=32):
    """Bound atomic transfers in bytes AND dimensions to avoid long sweeps."""
    if extent < tile or maximum < tile*tile*2:
        raise ValueError('Patch limits must accommodate at least one tile')
    columns = min(extent//tile*tile, maximum//(tile*2)//tile*tile)
    result = []
    for (x, y, right, bottom), payload in regions:
        stride = (right-x)*2
        for left in range(x,right,columns):
            edge = min(left+columns,right)
            rows = min(extent//tile*tile, maximum//((edge-left)*2)//tile*tile)
            for top in range(y,bottom,rows):
                end = min(top+rows,bottom)
                patch = b''.join(payload[(row-y)*stride+(left-x)*2:(row-y)*stride+(edge-x)*2] for row in range(top,end))
                result.append(((left,top,edge,end),patch))
    return result


def spatial_rank(x,y):
    """Disperse every 4px tile, including thin rim/status patches.

    A 32px rank left eight neighbouring tile rows tied, restoring a local
    vertical sweep. Reverse all seven tile-coordinate bits instead.
    """
    x,y = x//4,y//4
    rank = 0
    for bit in range(7):
        rank = (rank<<1) | ((x>>bit)&1)
        rank = (rank<<1) | ((y>>bit)&1)
    return rank


class DisplayBudget:
    """Rim first, status next, oldest dirty face tiles next. No frame backlog."""
    def __init__(self, geometry=(160, 229, 139, 183), status_top=416):
        self.dirty_since = {}
        self.bytes_per_second = 160000
        self.angles = None
        self.geometry = geometry
        self.status_top = status_top

    def is_rim(self,x,y):
        return rim_tile(x,y,angles=self.angles,geometry=self.geometry)

    def plan(self, previous, current, clusters, tick, angles=None, unknown_tiles=None):
        self.angles = angles
        regions = bounded_regions(update_regions(previous,current,tile=4,clusters=clusters,priority_rim=True,priority_arcs=angles,
            rim_geometry=self.geometry,status_top=self.status_top,force_tiles=unknown_tiles),tile=4)
        dirty = set()
        for (x,y,right,bottom), _ in regions:
            for top in range(y,bottom,4):
                for left in range(x,right,4):
                    key = (left//4,top//4)
                    dirty.add(key)
                    self.dirty_since.setdefault(key,tick)
        self.dirty_since = {key:age for key,age in self.dirty_since.items() if key in dirty}
        def rank(region):
            (x,y,right,bottom),_ = region
            age = min(self.dirty_since[(left//4,top//4)] for top in range(y,bottom,4) for left in range(x,right,4))
            priority = 0 if self.is_rim(x,y) else 1 if y>=self.status_top else 2
            # The rim must not revert to scanline order during broad changes.
            # Age first also prevents a busy leading arc starving its old tail.
            return (priority,age,spatial_rank(x,y),y,x)
        return sorted(regions,key=rank)

    def delivered(self,region):
        """Only completed patches lose their age; unsent work keeps its turn."""
        (x,y,right,bottom),_ = region
        for top in range(y,bottom,4):
            for left in range(x,right,4):
                self.dirty_since.pop((left//4,top//4),None)

    def fits(self, region, remaining):
        return (len(region[1])+6)/self.bytes_per_second + .003 <= remaining

    def observe(self, byte_count, seconds):
        if seconds > 0:
            self.bytes_per_second = .8*self.bytes_per_second + .2*byte_count/seconds


def update_regions(previous, current, tile=8, clusters=None, priority_rim=False, priority_arcs=None,
                   rim_geometry=(160, 229, 139, 183), status_top=416, force_tiles=None):
    """Coalesce changed RGB565 tiles; unchanged pixels require no USB traffic."""
    full = [((0, 0, WIDTH, HEIGHT), current)]
    if previous is None:
        return full
    if previous == current and not force_tiles:
        return []
    before = Image.frombytes('RGB', (WIDTH, HEIGHT), bytes(previous), 'raw', 'BGR;16')
    after = Image.frombytes('RGB', (WIDTH, HEIGHT), bytes(current), 'raw', 'BGR;16')
    difference = ImageChops.difference(before, after)
    def group_at(x, y):
        if priority_rim:
            if rim_tile(int(x//tile)*tile,int(y//tile)*tile,tile,priority_arcs,geometry=rim_geometry):
                return -2
            if y >= status_top:
                return -1
        if not clusters:
            return 0
        if y >= 426:
            return len(clusters)
        return min(range(len(clusters)), key=lambda i: (x-clusters[i][0])**2+(y-clusters[i][1])**2)
    rects, active = [], {}
    for y in range(0, HEIGHT, tile):
        runs, start, run_group = [], None, None
        for x in range(0, WIDTH + tile, tile):
            changed = x < WIDTH and ((force_tiles and (x//tile,y//tile) in force_tiles) or
                difference.crop((x, y, min(x + tile, WIDTH), min(y + tile, HEIGHT))).getbbox() is not None)
            group = group_at(x+tile/2, y+tile/2) if changed else None
            if start is not None and (not changed or group != run_group):
                runs.append((run_group, start, min(x, WIDTH)))
                start = None
            if changed and start is None:
                start = x
                run_group = group
        following = {}
        for group, x, right in runs:
            rect = active.pop((group, x, right), [x, y, right, y])
            rect[3] = min(y + tile, HEIGHT)
            following[(group, x, right)] = rect
        rects.extend(active.values())
        active = following
    rects.extend(active.values())
    if clusters:
        order=sorted(range(len(clusters)), key=lambda i: (clusters[i][0]-160)**2+(clusters[i][1]-239)**2)
        priority={group:rank for rank, group in enumerate(order)}
        priority[-2]=-2
        priority[-1]=-1
        priority[len(clusters)]=len(clusters)
        rects.sort(key=lambda r: (priority[group_at((r[0]+r[2])/2,(r[1]+r[3])/2)], (r[0]-160)**2+(r[1]-239)**2))
    regions = []
    for x, y, right, bottom in rects:
        payload = b''.join(current[(row * WIDTH + x) * 2:(row * WIDTH + right) * 2] for row in range(y, bottom))
        regions.append(((x, y, right, bottom), payload))
    # Use full-frame transfer if region headers/payload would cost more bytes.
    return regions if priority_rim or sum(len(payload) + 6 for _, payload in regions) < len(current) + 6 else full


