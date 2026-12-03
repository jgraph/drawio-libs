#!/usr/bin/env python3
"""Validator for drawio-libs mxlibrary files.

Checks (per the conventions used across this repo):
  - file is <mxlibrary [title="..."]>[JSON array]</mxlibrary>
  - every entry has w/h > 0 and a non-empty title (titles are the search
    signal for the drawio-icons corpus; titleless entries are unindexable)
  - every entry is either a data image entry, an uncompressed
    entity-escaped mxGraphModel image entry (the editableCssRules format) or
    an edge-only model (connectors such as cables: edge cells, no labels, no
    images)
  - every embedded SVG decodes, parses, and contains no script,
    foreignObject, event handlers, or external references
  - with --vector-only: no raster images anywhere (embedded PNG/JPEG/GIF/
    BMP/WebP, <image> elements) - for sets published as vector artwork
  - optionally writes an HTML contact sheet for visual review

Exit code is non-zero on any structural failure.
"""

import argparse
import base64
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

FORBIDDEN_RE = re.compile(
    r'<\s*(script|foreignObject)\b|\bon[a-zA-Z]+\s*=|javascript:', re.I)
LIB_RE = re.compile(r'^<mxlibrary(\s[^>]*)?>(.*)</mxlibrary>\s*$', re.S)
IMAGE_RE = re.compile(r'image=data:image/svg\+xml,([A-Za-z0-9+/=]+);')
CSS_EXTERNAL_RE = re.compile(
    r'@import|url\(\s*["\']?\s*(?!#|data:image/svg\+xml)[^)\s"\']', re.I)
RASTER_RE = re.compile(r'data:image/(png|jpe?g|gif|bmp|webp)|<\s*image\b', re.I)


def external_refs(svg_text):
    refs = []
    for m in re.finditer(r'(?:xlink:)?href\s*=\s*["\']([^"\']+)', svg_text):
        if not m.group(1).startswith(('#', 'data:')):
            refs.append(m.group(1))
    return refs


def check_svg(svg_text, errors, prefix):
    if FORBIDDEN_RE.search(svg_text):
        errors.append(prefix + ': forbidden content (script/foreignObject/'
                      'event handler/javascript:)')
    ext = external_refs(svg_text)
    if ext:
        errors.append(prefix + ': external reference ' + ext[0])
    # CSS can load too: the editor inlines editable icons into the page, so
    # @import or url() to anything but #id would fetch from outside
    if CSS_EXTERNAL_RE.search(svg_text):
        errors.append(prefix + ': external reference in CSS (@import or url())')
    try:
        ET.fromstring(svg_text)
    except ET.ParseError as e:
        errors.append(prefix + ': SVG parse error: %s' % e)


def edge_model(x, errors, prefix):
    """An edge-only entry: its model as XML, or None after an error."""
    model = x.replace('&lt;', '<').replace('&gt;', '>').replace(
        '&quot;', '"').replace('&amp;', '&')
    if FORBIDDEN_RE.search(model):
        errors.append(prefix + ': forbidden content in the model')
        return None
    try:
        root = ET.fromstring(model)
    except ET.ParseError as e:
        errors.append(prefix + ': model parse error: %s' % e)
        return None
    drawn = [c for c in root.iter('mxCell') if c.get('id') not in ('0', '1')]
    if not drawn or any(c.get('edge') != '1' or c.get('vertex') or
                        'image=' in (c.get('style') or '') or c.get('value')
                        for c in drawn):
        errors.append(prefix + ': xml entry without an image must be an '
                      'edge-only model (edge cells, no labels, no images)')
        return None
    return root


def edge_preview(root, w, h):
    """Small inline SVG of the edges, for the contact sheet."""
    lines = []
    for c in root.iter('mxCell'):
        if c.get('edge') != '1':
            continue
        style = dict(kv.split('=', 1) for kv in (c.get('style') or '').split(';')
                     if '=' in kv)
        g = c.find('mxGeometry')
        pts = []
        for tag in ('sourcePoint',):
            pt = g.find("mxPoint[@as='%s']" % tag)
            if pt is not None:
                pts.append(pt)
        arr = g.find("Array[@as='points']")
        if arr is not None:
            pts += list(arr.findall('mxPoint'))
        pt = g.find("mxPoint[@as='targetPoint']")
        if pt is not None:
            pts.append(pt)
        xy = ' '.join('%s,%s' % (p.get('x', '0'), p.get('y', '0')) for p in pts)
        colour = style.get('strokeColor', '#000000')
        if not re.match(r'^#[0-9a-fA-F]{3,8}$', colour):
            colour = '#000000'
        lines.append('<polyline points="%s" fill="none" stroke="%s" '
                     'stroke-width="%s"/>' % (
                         html.escape(xy), colour,
                         re.sub(r'[^0-9.]', '', style.get('strokeWidth', '1')) or '1'))
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="-2 -2 %s %s">%s'
           '</svg>' % (w + 4, h + 4, ''.join(lines)))
    return 'data:image/svg+xml;base64,' + base64.b64encode(
        svg.encode('utf-8')).decode('ascii')


def validate(path, sheet_items, errors, vector_only=False):
    text = Path(path).read_text(encoding='utf-8')
    m = LIB_RE.match(text)
    if m is None:
        errors.append('%s: not a valid <mxlibrary> wrapper' % path)
        return 0
    try:
        entries = json.loads(m.group(2))
    except json.JSONDecodeError as e:
        errors.append('%s: JSON parse error: %s' % (path, e))
        return 0
    if not isinstance(entries, list) or len(entries) == 0:
        errors.append('%s: empty or non-array library' % path)
        return 0

    untitled = 0
    for i, e in enumerate(entries):
        prefix = '%s[%d]' % (Path(path).name, i)
        title = e.get('title', '')
        if not title:
            untitled += 1
        if not (isinstance(e.get('w'), (int, float)) and e['w'] > 0 and
                isinstance(e.get('h'), (int, float)) and e['h'] > 0):
            errors.append(prefix + ': bad w/h')
            continue
        svg_text = None
        if 'data' in e:
            data = e['data']
            if not data.startswith('data:image/svg+xml;base64,'):
                errors.append(prefix + ': unexpected data URI prefix')
                continue
            try:
                svg_text = base64.b64decode(
                    data.split(',', 1)[1]).decode('utf-8')
            except Exception as ex:
                errors.append(prefix + ': base64/utf8 decode: %s' % ex)
                continue
            uri = data
        elif 'xml' in e:
            x = e['xml']
            if '&lt;mxGraphModel&gt;' not in x:
                errors.append(prefix + ': xml entry is not an uncompressed '
                              'entity-escaped mxGraphModel')
                continue
            if 'image=' not in x:
                root = edge_model(x, errors, prefix)
                if root is not None and sheet_items is not None:
                    sheet_items.append((Path(path).name, title,
                                        edge_preview(root, e['w'], e['h'])))
                continue
            if 'editableCssRules=.*' not in x:
                errors.append(prefix + ': missing editableCssRules in style')
                continue
            if vector_only and RASTER_RE.search(x.replace('&lt;', '<')):
                errors.append(prefix + ': raster image in a vector-only set')
                continue
            im = IMAGE_RE.search(x)
            if im is None:
                errors.append(prefix + ': no base64 SVG image in style')
                continue
            try:
                svg_text = base64.b64decode(im.group(1)).decode('utf-8')
            except Exception as ex:
                errors.append(prefix + ': base64/utf8 decode: %s' % ex)
                continue
            uri = 'data:image/svg+xml;base64,' + im.group(1)
        else:
            errors.append(prefix + ': neither data nor xml entry')
            continue
        check_svg(svg_text, errors, prefix)
        if vector_only and RASTER_RE.search(svg_text):
            errors.append(prefix + ': raster image in a vector-only set')
        if sheet_items is not None:
            sheet_items.append((Path(path).name, title, uri))

    if untitled:
        errors.append('%s: %d entries without title (unindexable in icon '
                      'search)' % (path, untitled))
    return len(entries)


def write_sheet(items, out):
    parts = ['<meta charset="utf-8"><style>body{font:12px sans-serif;'
             'background:#fff;margin:16px}h2{margin:24px 0 8px}'
             '.g{display:flex;flex-wrap:wrap;gap:8px}'
             '.c{width:110px;text-align:center;padding:6px;'
             'border:1px solid #eee;border-radius:6px}'
             '.c img{width:48px;height:48px;object-fit:contain}'
             '.t{color:#555;word-wrap:break-word}</style>']
    current = None
    for lib, title, uri in items:
        if lib != current:
            if current is not None:
                parts.append('</div>')
            parts.append('<h2>%s</h2><div class="g">' % html.escape(lib))
            current = lib
        parts.append('<div class="c"><img src="%s" loading="lazy"/>'
                     '<div class="t">%s</div></div>' %
                     (uri, html.escape(title)))
    parts.append('</div>')
    Path(out).write_text(''.join(parts), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('files', nargs='+')
    ap.add_argument('--contact-sheet', default=None)
    ap.add_argument('--vector-only', action='store_true',
                    help='fail on any raster image (sets published as vector '
                         'artwork)')
    args = ap.parse_args()

    errors = []
    sheet_items = [] if args.contact_sheet else None
    total = 0
    for f in args.files:
        n = validate(f, sheet_items, errors, args.vector_only)
        print('%s: %d entries' % (f, n))
        total += n

    if args.contact_sheet and sheet_items:
        write_sheet(sheet_items, args.contact_sheet)
        print('contact sheet: %s (%d icons)' %
              (args.contact_sheet, len(sheet_items)))

    if errors:
        print('\n%d PROBLEM(S):' % len(errors))
        for e in errors[:40]:
            print('  ' + e)
        if len(errors) > 40:
            print('  ... %d more' % (len(errors) - 40))
        sys.exit(1)
    print('OK: %d total entries across %d file(s)' % (total, len(args.files)))


if __name__ == '__main__':
    main()
