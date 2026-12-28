"""V4.1. Stateless image operations. All history belongs to a point's FrameSample."""
from collections import Counter
import zlib

from PIL import Image, ImageChops, ImageFilter, ImageStat


def pack(image):
    return zlib.compress(image.tobytes(), 1)


def unpack(data):
    return Image.frombytes("L", (320, 192), zlib.decompress(data))


def components(mask):
    pixels = set()
    if not mask.getbbox():
        return
    for i, value in enumerate(mask.tobytes()):
        if value:
            pixels.add((i % mask.width, i // mask.width))
    while pixels:
        group = [pixels.pop()]
        for x, y in group:
            for u in range(x-1, x+2):
                for v in range(y-1, y+2):
                    if (u, v) in pixels:
                        pixels.remove((u, v))
                        group.append((u, v))
        yield group


def offset(a, b):
    return ImageStat.Stat(ImageChops.subtract(b, a, offset=128)).median[0]-128


def corrected(a, shift):
    return a.point(lambda p: max(0, min(255, p+shift)))


def learn(a, b, history):
    # Only past, repeatedly changing, high contrast glyph-sized components.
    raw = ImageChops.difference(a, b).point(lambda p: 255 if p >= 32 else 0)
    raw.paste(0, (0, 20, 320, 172))
    if ImageStat.Stat(raw).sum[0] > 255*450:
        return []
    found = []
    seen = set()
    for g in components(raw):
        if not 3 <= len(g) <= 80:
            continue
        xs, ys = zip(*g)
        l,t,r,d = min(xs),min(ys),max(xs),max(ys)
        if r-l > 16 or d-t > 12 or l < 26:
            continue
        strip = (max(0,l-44),max(0,t-2),l,min(192,d+3))
        if min(ImageStat.Stat(im.crop(strip)).stddev[0] for im in (a,b)) < 35:
            continue
        cell = ((l+r)//24, (t+d)//24)
        seen.add(cell)
        if history[cell] >= 2:
            found.extend(g)
    history.update(seen)
    return found if len(found) <= 140 else []


def features(a, b, glyphs):
    shift = offset(a[0], b[0])
    x, y = corrected(a[0], shift), b[0].copy()
    for p in glyphs:
        y.putpixel(p, x.getpixel(p))
    chroma = []
    bias = 0
    for left,right in zip(a[1:], b[1:]):
        v = offset(left,right)
        bias = max(bias, abs(v))
        chroma.append(ImageChops.difference(corrected(left,v),right))
    color = ImageChops.lighter(*chroma)
    peak = color.getextrema()[1]
    # Suppress isolated codec noise; retain the raw peak for saturated objects.
    color = color.filter(ImageFilter.GaussianBlur(.55))
    x,y = (im.filter(ImageFilter.GaussianBlur(.8)) for im in (x,y))
    delta = ImageChops.difference(x,y)
    mean = ImageStat.Stat(delta).mean[0]
    def cluster(im, threshold, limit):
        mask = im.point(lambda p: 255 if p > threshold else 0)
        if ImageStat.Stat(mask).sum[0] > limit*255:
            return limit+1
        return max((len(g) for g in components(mask)), default=0)
    size = cluster(delta,16,180)
    csize = cluster(color,12,48)
    # Worst quadrant SSIM, combined with localized connected components.
    score = 1.
    for i in (0,160):
        for j in (0,96):
            box = (i,j,i+160,j+96)
            u,v,e = (ImageStat.Stat(im.crop(box)) for im in (x,y,delta))
            m,n = u.mean[0],v.mean[0]
            loss = max(0,e.sum2[0]/e.count[0]-(m-n)**2)
            score = min(score,(2*m*n+6.5025)/(m*m+n*n+6.5025)*
                        (1-loss/(u.var[0]+v.var[0]+58.5225)))
    return score,shift,bias,peak,size,csize,mean,len(glyphs)


def glyph_candidates(x, y):
    # Require aligned neighbours and sparse high-contrast strokes, never mask a whole strip.
    diff = ImageChops.difference(x, y).point(lambda p: 255 if p >= 22 else 0)
    diff.paste(0, (0,20,320,172))
    if ImageStat.Stat(diff).sum[0] > 450*255:
        return []
    result = []
    for g in components(diff):
        if not 3 <= len(g) <= 80:
            continue
        xs,ys = zip(*g)
        l,t,r,d = min(xs),min(ys),max(xs),max(ys)
        if r-l>17 or not 2<=d-t<=12 or l<38:
            continue
        def textlike(im):
            strip = im.crop((l-38,t,l,d+1))
            if ImageStat.Stat(strip).stddev[0]<32:
                return False
            cols = strip.resize((38,1),Image.Resampling.BOX).tobytes()
            return sum(abs(i-j)>18 for i,j in zip(cols,cols[1:]))>=7
        if textlike(x) and textlike(y):
            result.extend(g)
    return result if len(result)<=120 else []


def median3(a,b,c):
    return ImageChops.lighter(ImageChops.darker(a,b),
                               ImageChops.darker(ImageChops.lighter(a,b),c))



def compact(diff, threshold, minimum):
    # Bound component work on busy images. Extensive differences always go to AI.
    mask = diff.point(lambda p: 255 if p > threshold else 0)
    if mask.histogram()[255] > 240:
        return True
    return any(len(group) >= minimum for group in components(mask))


def compare(previous, current, past=(), history=None):
    x, y = previous[0], current[0]
    shift = offset(x, y)
    if abs(shift) > 19:
        return "亮度变化"
    glyphs = set(learn(x, y, history if history is not None else Counter()))
    glyphs.update(glyph_candidates(x, y))
    if len(glyphs) > 150:
        return "水印区域异常"
    adjusted = corrected(x, shift)
    target = y.copy()
    for p in glyphs:
        target.putpixel(p, adjusted.getpixel(p))

    # Preserve 320x192 colour evidence before 80x48 pooling and background filtering.
    # Coloured targets are checked even in the timestamp strip.
    for a, b in zip(previous[3:], current[3:]):
        left, right = unpack(a), unpack(b)
        bias = offset(left, right)
        if abs(bias) > 13:
            return "整体色偏"
        diff = ImageChops.difference(corrected(left, bias), right)
        if diff.getextrema()[1] >= 48 or compact(diff, 21, 3):
            return "细小色彩变化"

    raw = ImageChops.difference(adjusted, target)
    if compact(raw, 52, 4):
        return "细小亮度变化"
    if len(past) == 2:
        older = [unpack(p) for p in past]
        median = median3(adjusted, *(corrected(im, offset(im, y)) for im in older))
        near = ImageChops.difference(median, target).point(lambda d: 255 if d <= 10 else 0)
        small = raw.point(lambda d: 255 if d <= 24 else 0)
        mask = ImageChops.darker(near, small)
        adjusted = Image.composite(Image.blend(adjusted, median, .5), adjusted, mask)

    delta = ImageChops.difference(adjusted, target)
    coarse = delta.resize((80,48), Image.Resampling.BOX)
    if coarse.getextrema()[1] > 34:
        if compact(coarse, 24, 2):
            return "局部强变化"
        # Isolated coarse cell: check its fine contour before treating it as noise.
        edge = ImageChops.difference(delta, delta.filter(ImageFilter.GaussianBlur(1)))
        if compact(edge, 17, 3):
            return "局部轮廓变化"
    score, _, _, peak, size, csize, mean, _ = features(
        (adjusted, *previous[1:3]), (target, *current[1:3]), ())
    if peak > 45 or csize > 4:
        return "局部颜色"
    if size >= 14:
        return "局部亮度"
    if mean > 3.88:
        return "整体差异"
    if score < .925:
        return "结构变化"
    return "未变"
