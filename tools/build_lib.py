#!/usr/bin/env python3
"""Generic SVG -> draw.io mxlibrary converter for drawio-libs.

Modes:
  mono-fill    strip fill colours, inject a .shape_fill CSS class so the
               editor's editableCssRules support makes the icon recolorable
  mono-stroke  strip stroke colours, inject a .shape_outline CSS class
  color        keep the artwork as-is (sanitized), plain data-URI entries
  color-editable
               keep the artwork's colours, but as one CSS class per colour
               (fill-26bdbb, stroke-ffffff; shapes drawn in the default black
               get fill-000000), in editableCssRules entries: every flat
               colour of a multi-colour shape is editable. Artwork that already
               styles its colour roles with classes keeps them. Gradient stop
               colours stay plain attributes (as CSS variables they render
               black in the editor); artwork with <use> is refused (shapes
               reached through it draw black) - use color mode for it.
  edges        --src is an mxlibrary file whose entries are edge-only models
               (connectors, e.g. cables): re-emitted in the escaped house
               format; anything but edge cells is refused

The mono entry format matches libs/hero-icons.xml / libs/material-symbols.xml:
an uncompressed, entity-escaped mxGraphModel wrapping a single image cell with
style shape=image;editableCssRules=.*;...;image=data:image/svg+xml,<base64>.
Graph.canonicalizeSvgCssRules only rewrites fill/stroke/stop-color found in
<style> rules, so all inline colour attributes must be stripped here.

Every entry gets a title: titles are the only search signal the
drawio-icons corpus indexes for these sets (FTS name column, weight 4.0).
"""

import argparse
import base64
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SVG_NS = 'http://www.w3.org/2000/svg'
XLINK_NS = 'http://www.w3.org/1999/xlink'

MODEL_TEMPLATE = (
    '&lt;mxGraphModel&gt;&lt;root&gt;&lt;mxCell id="0"/&gt;'
    '&lt;mxCell id="1" parent="0"/&gt;'
    '&lt;mxCell id="2" value="" style="shape=image;editableCssRules=.*;'
    'verticalLabelPosition=bottom;verticalAlign=top;imageAspect=0;'
    'aspect=fixed;image=data:image/svg+xml,{b64};imageBackground=none;" '
    'vertex="1" parent="1"&gt;'
    '&lt;mxGeometry width="{w}" height="{h}" as="geometry"/&gt;'
    '&lt;/mxCell&gt;&lt;/root&gt;&lt;/mxGraphModel&gt;'
)

COLOR_VALUE = re.compile(
    r'^(#[0-9a-fA-F]{3,8}|rgb|rgba|hsl|hsla|currentColor|[a-zA-Z]+)', re.I)
RESIDUAL_COLOR = re.compile(r'(#[0-9a-fA-F]{3,8}\b|rgb\s*\(|hsl\s*\()')
DROP_ATTR_PREFIXES = ('data-', 'aria-')
DROP_ATTRS = ('class', 'xml:space')
DROP_ELEMENTS = ('script', 'foreignObject', 'metadata', 'title', 'desc')
COLOR_PROPS = ('fill', 'stroke', 'stop-color')
EDITABLE_PROPS = ('fill', 'stroke')     # stop colours: see colours_to_classes
SHAPES = ('path', 'rect', 'circle', 'ellipse', 'polygon', 'polyline', 'text')


def local(tag):
    return tag.split('}')[-1] if '}' in tag else tag


def parse_svg(path):
    # Some sources carry BOMs, doctypes or comments before <svg>
    text = path.read_text(encoding='utf-8-sig', errors='replace')
    idx = text.find('<svg')
    if idx < 0:
        raise ValueError('no <svg> element')
    return ET.fromstring(text[idx:])


def is_color(value):
    v = value.strip()
    if v in ('none', 'transparent', 'inherit', ''):
        return False
    return bool(COLOR_VALUE.match(v))


def scrub_style_attr(el, drop_props):
    style = el.attrib.get('style')
    if style is None:
        return
    kept = []
    for decl in style.split(';'):
        if ':' not in decl:
            continue
        prop, value = decl.split(':', 1)
        if prop.strip().lower() in drop_props and is_color(value):
            continue
        kept.append(decl.strip())
    if kept:
        el.set('style', ';'.join(kept))
    else:
        del el.attrib['style']


def clean_tree(root, mode, warnings):
    """Sanitize and (for mono modes) strip colours across the whole tree."""
    strip_props = ()
    if mode == 'mono-fill':
        strip_props = ('fill',)
    elif mode == 'mono-stroke':
        strip_props = ('stroke',)

    for el in list(root.iter()):
        name = local(el.tag)
        if name in DROP_ELEMENTS:
            # ET has no parent pointers; mark for removal below instead
            el.tag = '__drop__'
            continue
        for attr in list(el.attrib):
            la = local(attr)
            if la.startswith('on'):
                del el.attrib[attr]
            elif la.startswith(DROP_ATTR_PREFIXES):
                del el.attrib[attr]
            elif la in DROP_ATTRS and mode not in ('color', 'color-editable'):
                # class/style-element styling must survive in color mode
                del el.attrib[attr]
            elif la == 'href' and not el.attrib[attr].startswith('#'):
                raise ValueError('external href: ' + el.attrib[attr])
        if mode not in ('color', 'color-editable'):
            if name == 'style':
                warnings.append('dropped upstream <style> element')
                el.tag = '__drop__'
                continue
            for prop in strip_props:
                value = el.attrib.get(prop)
                if value is not None and is_color(value):
                    del el.attrib[prop]
            scrub_style_attr(el, strip_props)

    def prune(parent):
        for child in list(parent):
            if child.tag == '__drop__':
                parent.remove(child)
            else:
                prune(child)
    prune(root)


def colour_class(prop, value):
    v = value.strip().lower()
    if re.match(r'^#[0-9a-f]{3}$', v):
        v = '#' + ''.join(c * 2 for c in v[1:])
    name = re.sub(r'[^a-z0-9]+', '', v)
    return '%s-%s' % ({'fill': 'fill', 'stroke': 'stroke', 'stop-color': 'stop'}[prop], name), v


def colours_to_classes(root):
    """color-editable: inline fill/stroke/stop-color values become one CSS
    class per colour (editable in the editor via editableCssRules); returns
    the CSS rules. none and url() references stay as attributes."""
    rules = {}
    # Gradient stops keep plain stop-color attributes: the editor's colour
    # variables are set on the <use> of the inlined icon, gradients resolve
    # outside it, and variable stop colours render black. Stop-colour class
    # rules of the artwork become attributes again.
    stop_rules = {}
    for el in root.iter():
        if local(el.tag) == 'style' and el.text:
            def keep(m):
                sel, body = m.group(1).strip(), m.group(2)
                decl = re.fullmatch(r'\s*stop-color\s*:\s*([^;]+?)\s*;?\s*', body)
                if decl and re.fullmatch(r'\.[\w-]+', sel):
                    stop_rules[sel[1:]] = decl.group(1)
                    return ''
                return m.group(0)
            el.text = re.sub(r'([^{}]+)\{([^}]*)\}', keep, el.text)
    for el in root.iter():
        if local(el.tag) == 'stop' and el.attrib.get('class'):
            classes = el.attrib['class'].split()
            for c in [c for c in classes if c in stop_rules]:
                el.set('stop-color', stop_rules[c])
                classes.remove(c)
            if classes:
                el.set('class', ' '.join(classes))
            else:
                del el.attrib['class']
    # classes the artwork's own <style> rules already paint with a fill
    own_fill = set()
    for el in root.iter():
        if local(el.tag) == 'style' and el.text:
            for sel, body in re.findall(r'([^{}]+)\{([^}]*)\}', el.text):
                if re.search(r'(^|;)\s*fill\s*:', body):
                    own_fill.update(re.findall(r'\.([\w-]+)', sel))

    def walk(el, fill_set):
        name = local(el.tag)
        if name in ('clipPath', 'mask', 'pattern', 'symbol'):
            return
        decls = {}
        style = el.attrib.get('style')
        if style:
            kept = []
            for decl in style.split(';'):
                if ':' not in decl:
                    continue
                prop, value = decl.split(':', 1)
                if (prop.strip().lower() in EDITABLE_PROPS and is_color(value) and
                        not value.strip().startswith('url(')):
                    decls[prop.strip().lower()] = value
                else:
                    kept.append(decl.strip())
            if kept:
                el.set('style', ';'.join(kept))
            else:
                del el.attrib['style']
        for prop in EDITABLE_PROPS:
            value = el.attrib.get(prop)
            # gradient/pattern references stay attributes: not editable, and
            # ids inside CSS would miss the prefixing of exported copies
            if (value is not None and is_color(value) and
                    not value.strip().startswith('url(')):
                decls.setdefault(prop, value)
                del el.attrib[prop]
        classes = el.attrib.get('class', '').split()
        for prop, value in sorted(decls.items()):
            cls, v = colour_class(prop, value)
            rules[cls] = (prop, v)
            classes.append(cls)
        has_fill = (fill_set or 'fill' in decls or el.attrib.get('fill') is not None or
                    any((c in rules and rules[c][0] == 'fill') or c in own_fill
                        for c in classes))
        if name in SHAPES and not has_fill:
            cls, v = colour_class('fill', '#000000')
            rules[cls] = ('fill', v)
            classes.append(cls)
        if classes:
            el.set('class', ' '.join(classes))
        for child in el:
            walk(child, has_fill and name != 'defs')

    for child in root:
        walk(child, False)
    return ''.join('.%s{%s:%s;}' % (cls, prop, v) for cls, (prop, v) in sorted(rules.items()))


def process_svg(path, mode, warnings):
    root = parse_svg(path)
    if local(root.tag) != 'svg':
        raise ValueError('root element is ' + root.tag)

    # Keep only viewBox for geometry; synthesize it when missing
    width = root.attrib.pop('width', None)
    height = root.attrib.pop('height', None)
    if 'viewBox' not in root.attrib:
        if width and height:
            w = re.sub(r'[a-z%]+$', '', width)
            h = re.sub(r'[a-z%]+$', '', height)
            root.set('viewBox', '0 0 %s %s' % (w, h))
        else:
            raise ValueError('no viewBox and no width/height')

    clean_tree(root, mode, warnings)

    if mode == 'color-editable':
        css = colours_to_classes(root)
        if css:
            style = ET.Element('{%s}style' % SVG_NS)
            style.set('type', 'text/css')
            style.text = css
            root.insert(0, style)
        if not any(local(el.tag) == 'style' for el in root.iter()):
            warnings.append('no colour classes: nothing editable')
        # the editor inlines editable icons as a <symbol>; shapes reached
        # through <use> inside it lose the colour variables and draw black
        if any(local(el.tag) == 'use' for el in root.iter()):
            raise ValueError('<use> in a color-editable entry draws black in '
                             'the editor: build it in color mode')

    # Stroke sets occasionally carry solid detail paths (fill="currentColor"
    # dice pips etc.); give those their own editable rule instead of leaving
    # them fixed black
    solid_used = False
    if mode == 'mono-stroke':
        for el in root.iter():
            v = el.attrib.get('fill')
            if v is not None and is_color(v):
                del el.attrib['fill']
                el.set('class', 'shape_solid')
                solid_used = True

    if mode == 'color-editable':
        # colours left outside the <style> rules are not editable
        body = ''.join(ET.tostring(c, encoding='unicode') for c in root
                       if local(c.tag) != 'style')
        # url(#face-shade) is a reference, not the colour #face
        body = re.sub(r'url\(#[^)]*\)|href="#[^"]*"|stop-color="[^"]*"', '', body)
        if RESIDUAL_COLOR.search(body):
            warnings.append('residual colour values (will not fully recolor)')
    elif mode != 'color':
        # Residual scan must run before the #000000 rule is injected
        body = ''.join(ET.tostring(c, encoding='unicode') for c in root)
        if RESIDUAL_COLOR.search(body):
            warnings.append('residual colour values (will not fully recolor)')
        class_name = 'shape_fill' if mode == 'mono-fill' else 'shape_outline'
        css_prop = 'fill' if mode == 'mono-fill' else 'stroke'
        children = list(root)
        for child in children:
            root.remove(child)
        style = ET.SubElement(root, '{%s}style' % SVG_NS)
        style.set('type', 'text/css')
        style.text = '.%s{%s:#000000;}' % (class_name, css_prop)
        if solid_used:
            style.text += '.shape_solid{fill:#000000;}'
        group = ET.SubElement(root, '{%s}g' % SVG_NS)
        group.set('class', class_name)
        group.extend(children)

    if width and height:
        size = (float(re.sub(r'[a-z%]+$', '', width)), float(re.sub(r'[a-z%]+$', '', height)))
    else:
        vb = [float(v) for v in re.split(r'[\s,]+', root.attrib['viewBox'].strip())]
        size = (vb[2], vb[3])
    return ET.tostring(root, encoding='unicode'), size


def num(v):
    v = round(v, 2)
    return int(v) if v == int(v) else v


def escape_model(xml):
    """Uncompressed models are stored entity-escaped inside <mxlibrary>."""
    if '&lt;mxGraphModel&gt;' in xml:
        return xml
    return xml.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def edge_entries(src):
    """Entries of an mxlibrary file whose models hold edge cells only."""
    text = Path(src).read_text(encoding='utf-8')
    m = re.match(r'^\s*<mxlibrary[^>]*>(.*)</mxlibrary>\s*$', text, re.S)
    if m is None:
        raise SystemExit('%s: not an <mxlibrary> file' % src)
    out = []
    for e in json.loads(m.group(1)):
        x = e.get('xml', '')
        if '&lt;' in x:
            x = x.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')
        cells = ET.fromstring(x).findall('./root/mxCell')
        drawn = [c for c in cells if c.get('id') not in ('0', '1')]
        if not drawn or any(c.get('edge') != '1' or c.get('vertex') or
                            'image=' in (c.get('style') or '') or c.get('value')
                            for c in drawn):
            raise SystemExit('%s: entry %r is not an edge-only model' % (src, e.get('title')))
        out.append({'xml': escape_model(x), 'w': e['w'], 'h': e['h'], 'title': e.get('title', '')})
    return out


def default_title(stem, strip_prefix, strip_suffix, capture):
    s = stem
    if capture:
        m = re.match(capture, s)
        if m and m.groups():
            s = m.group(1)
    for p in strip_prefix:
        if s.startswith(p):
            s = s[len(p):]
    for p in strip_suffix:
        if s.endswith(p):
            s = s[:-len(p)]
    words = [w for w in re.split(r'[-_\s]+', s) if w]
    return ' '.join(
        w if (w.isupper() and len(w) > 1) else w[:1].upper() + w[1:]
        for w in words)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--mode', required=True,
                    choices=['mono-fill', 'mono-stroke', 'color',
                             'color-editable', 'edges'])
    ap.add_argument('--src', required=True,
                    help='directory of SVG files (edges: an mxlibrary file)')
    ap.add_argument('--glob', default='*.svg')
    ap.add_argument('--out', required=True)
    ap.add_argument('--set-title', default=None,
                    help='mxlibrary title attribute (pretty set name for the '
                         'drawio-icons corpus; the editor ignores it)')
    ap.add_argument('--w', type=float, default=None,
                    help='drop width of every entry')
    ap.add_argument('--h', type=float, default=None,
                    help='drop height of every entry')
    ap.add_argument('--scale', type=float, default=None,
                    help='drop size = the SVG width/height times this (one '
                         'scale for a set drawn at one scale keeps its line '
                         'weights equal; 1 = the size the SVG states)')
    ap.add_argument('--size-map', default=None,
                    help='JSON file mapping stem -> [w, h] (overrides '
                         '--w/--h/--scale)')
    ap.add_argument('--no-sort', action='store_true',
                    help='keep the file order (by file name) instead of '
                         'sorting by title')
    ap.add_argument('--strip-prefix', action='append', default=[])
    ap.add_argument('--strip-suffix', action='append', default=[])
    ap.add_argument('--title-capture', default=None,
                    help='regex; group(1) of a match on the stem becomes the '
                         'title source')
    ap.add_argument('--title-map', default=None,
                    help='JSON file mapping stem -> exact title (overrides)')
    ap.add_argument('--exclude', action='append', default=[],
                    help='regex on the stem; matching files are skipped')
    ap.add_argument('--expect', type=int, default=None)
    ap.add_argument('--report', default=None, help='write stats JSON here')
    args = ap.parse_args()

    ET.register_namespace('', SVG_NS)
    ET.register_namespace('xlink', XLINK_NS)

    title_map = {}
    if args.title_map:
        title_map = json.loads(Path(args.title_map).read_text())
    size_map = {}
    if args.size_map:
        size_map = json.loads(Path(args.size_map).read_text())
    if (args.mode != 'edges' and args.scale is None and not size_map and
            (args.w is None or args.h is None)):
        ap.error('give --w and --h, --scale or --size-map')

    if args.mode == 'edges':
        entries = edge_entries(args.src)
        for e in entries:
            e['title'] = title_map.get(e['title'], e['title'])
        if not args.no_sort:
            entries.sort(key=lambda e: e['title'].lower())
        write_library(args, entries, [], {})
        return

    files = sorted(Path(args.src).glob(args.glob))
    excludes = [re.compile(x) for x in args.exclude]
    entries = []
    all_warnings = {}
    skipped = []

    for f in files:
        stem = f.stem
        if any(x.search(stem) for x in excludes):
            skipped.append(stem)
            continue
        warnings = []
        try:
            svg, natural = process_svg(f, args.mode, warnings)
        except ValueError as e:
            all_warnings[stem] = ['SKIPPED: ' + str(e)]
            skipped.append(stem)
            continue
        if warnings:
            all_warnings[stem] = warnings
        b64 = base64.b64encode(svg.encode('utf-8')).decode('ascii')
        title = title_map.get(stem) or default_title(
            stem, args.strip_prefix, args.strip_suffix, args.title_capture)
        if stem in size_map:
            w, h = size_map[stem]
        elif args.scale is not None:
            w, h = natural[0] * args.scale, natural[1] * args.scale
        else:
            w, h = args.w, args.h
        w, h = num(w), num(h)
        if args.mode == 'color':
            entries.append({
                'data': 'data:image/svg+xml;base64,' + b64,
                'w': w, 'h': h,
                'title': title, 'aspect': 'fixed'})
        else:
            entries.append({
                'xml': MODEL_TEMPLATE.format(b64=b64, w=w, h=h),
                'title': title, 'w': w, 'h': h,
                'aspect': 'fixed', 'editableCssRules': '.*'})

    if not args.no_sort:
        entries.sort(key=lambda e: e['title'].lower())
    write_library(args, entries, skipped, all_warnings)


def write_library(args, entries, skipped, all_warnings):

    dupes = {}
    for e in entries:
        dupes[e['title']] = dupes.get(e['title'], 0) + 1
    dupe_titles = sorted(t for t, n in dupes.items() if n > 1)

    attr = ''
    if args.set_title:
        attr = ' title="%s"' % (args.set_title.replace('&', '&amp;')
                                .replace('"', '&quot;').replace('<', '&lt;'))
    payload = '<mxlibrary%s>\n%s\n</mxlibrary>' % (attr, json.dumps(entries))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(payload, encoding='utf-8')

    size = out.stat().st_size
    print('%s: %d entries, %.1f KB (avg %.2f KB/entry)' %
          (out, len(entries), size / 1024.0,
           size / 1024.0 / max(1, len(entries))))
    if skipped:
        print('  skipped %d: %s%s' % (len(skipped), ', '.join(skipped[:8]),
                                      '...' if len(skipped) > 8 else ''))
    if dupe_titles:
        print('  duplicate titles (%d): %s%s' %
              (len(dupe_titles), ', '.join(dupe_titles[:8]),
               '...' if len(dupe_titles) > 8 else ''))
    if all_warnings:
        print('  warnings on %d files:' % len(all_warnings))
        for stem in list(all_warnings)[:10]:
            print('    %s: %s' % (stem, '; '.join(all_warnings[stem])))
        if len(all_warnings) > 10:
            print('    ... %d more' % (len(all_warnings) - 10))
    if args.report:
        Path(args.report).write_text(json.dumps({
            'out': str(out), 'entries': len(entries), 'bytes': size,
            'skipped': skipped, 'duplicateTitles': dupe_titles,
            'warnings': all_warnings}, indent=1))
    if args.expect is not None and len(entries) != args.expect:
        print('  EXPECT MISMATCH: wanted %d, got %d' %
              (args.expect, len(entries)))
        sys.exit(1)


if __name__ == '__main__':
    main()
