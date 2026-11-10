"""
Parse GB/T 4754-2017 PDF layout text into a structured Excel file.
Output format mirrors 生产力3.html columns:
    门类, 大类, 中类, 小类, 说明, 描述, 产品
"""
import re
import json
import pandas as pd

LAYOUT_PATH = '/Users/admin/202607/zstp/国民经济行业分类_layout.txt'
JSON_PATH = '/Users/admin/202607/zstp/国民经济行业分类_parsed.json'
EXCEL_PATH = '/Users/admin/202607/zstp/国民经济行业分类.xlsx'

# Category line patterns (ordered by specificity: 4-digit first)
PATTERNS = [
    ('xiaolei', re.compile(r'^\s*(\d{4})\s+(.*)$')),
    ('zhonglei', re.compile(r'^\s*(\d{3})\s+(.*)$')),
    ('dalei', re.compile(r'^\s*(\d{2})\s+(.*)$')),
    ('menlei', re.compile(r'^\s*([A-Z])\s+(\S.*)$')),
]

DESC_MARKERS = ['指', '也称', '本', '包括']


def is_header_or_noise(line):
    s = line.strip()
    if not s:
        return True
    # Page headers
    if s in {'代 码', '类 别 名 称', '说 明'}:
        return True
    if re.match(r'^门类\s+大类\s+中类\s+小类$', s):
        return True
    # Page numbers
    if re.match(r'^\s*\d+\s*$', s):
        return True
    # Form feed
    if s == '\f' or s == '':
        return True
    return False


def split_name_desc(rest, level):
    """Split category name from description start marker."""
    rest = rest.strip()

    # First, split on 2+ consecutive spaces (PDF layout artifact)
    parts = re.split(r'\s{2,}', rest, maxsplit=1)
    if len(parts) == 2:
        name = parts[0].strip()
        desc = parts[1].strip()
        # Only treat as name+desc if name looks like a category name
        # (not too short, not starting with a digit that's part of code)
        if len(name) >= 2:
            return name, desc

    # Fall back to marker-based splitting
    desc_start = len(rest)
    for marker in DESC_MARKERS:
        idx = rest.find(marker)
        if idx != -1 and idx < desc_start:
            desc_start = idx
    if desc_start == len(rest):
        return rest, ''
    name = rest[:desc_start].strip()
    desc = rest[desc_start:].strip()
    return name, desc


def parse_categories(text):
    lines = text.split('\n')
    categories = []
    current = None

    def flush():
        nonlocal current
        if current:
            categories.append(current)
            current = None

    for raw in lines:
        line = raw.rstrip()
        if is_header_or_noise(line):
            continue

        matched = None
        for level, pat in PATTERNS:
            m = pat.match(line)
            if m:
                matched = (level, m.group(1), m.group(2).strip())
                break

        if matched:
            flush()
            level, code, rest = matched

            # Special case: 中类 line also carries its single 小类 code
            # e.g. "061   0610   烟煤和无烟煤开采洗选" or "019   0190   其他农业"
            if level == 'zhonglei' and rest.strip().startswith(code):
                m2 = re.match(r'^(\d{4})\s+(.*)$', rest.strip())
                if m2 and m2.group(1).startswith(code):
                    xiaolei_code = m2.group(1)
                    xiaolei_rest = m2.group(2).strip()
                    xiaolei_name, xiaolei_desc = split_name_desc(xiaolei_rest, 'xiaolei')
                    zhonglei_name, zhonglei_desc = split_name_desc(xiaolei_rest, 'zhonglei')

                    # Emit 中类 first
                    current = {
                        'level': 'zhonglei',
                        'code': code,
                        'name': zhonglei_name,
                        'description': zhonglei_desc,
                    }
                    flush()

                    # Then start 小类 as current
                    current = {
                        'level': 'xiaolei',
                        'code': xiaolei_code,
                        'name': xiaolei_name,
                        'description': xiaolei_desc,
                    }
                    continue

            name, desc = split_name_desc(rest, level)
            current = {
                'level': level,
                'code': code,
                'name': name,
                'description': desc,
            }
        else:
            if current is not None:
                current['description'] += ' ' + line.strip()

    flush()
    return categories


def build_tree(categories):
    """Attach hierarchy fields to each 小类 record."""
    current = {'menlei': None, 'dalei': None, 'zhonglei': None}
    rows = []
    for cat in categories:
        level = cat['level']
        code = cat['code']
        if level == 'menlei':
            current['menlei'] = cat
            current['dalei'] = None
            current['zhonglei'] = None
        elif level == 'dalei':
            current['dalei'] = cat
            current['zhonglei'] = None
        elif level == 'zhonglei':
            current['zhonglei'] = cat
        elif level == 'xiaolei':
            men = current['menlei'] or {}
            da = current['dalei'] or {}
            zhong = current['zhonglei'] or {}
            rows.append({
                '门类': f"{men.get('code', '')} {men.get('name', '')}".strip(),
                '大类': f"{da.get('code', '')} {da.get('name', '')}".strip(),
                '中类': f"{zhong.get('code', '')} {zhong.get('name', '')}".strip(),
                '小类': f"{cat['code']} {cat['name']}".strip(),
                '说明': '',
                '描述': cat['description'].strip(),
                '产品': '',  # populated later
                '_code': cat['code'],
            })
    return rows


def extract_products(desc):
    """Conservative product extraction from a 小类 description.

    Only extracts explicit lists introduced by 包括/包括下列, and avoids
    process verbs (进行...) and excluded items (但不包括...).
    """
    if not desc:
        return []

    # Strip trailing process/exclusion clauses so they don't pollute extraction
    cleaned = re.split(r'(?:进行|但不包括|以及|其中)[^，。；]*', desc)[0]

    products = []

    # 1. Pattern: 包括下列...：—A；—B；...  or  包括下列...：A、B、C
    m = re.search(r'包括下列[^：:]*[：:]([^。；]+)', cleaned)
    if m:
        seg = m.group(1)
        items = re.split(r'[；;，,、]', seg)
        for item in items:
            item = re.sub(r'^[—\-\s]+', '', item).strip()
            item = re.split(r'[：:]', item)[0].strip()
            item = re.split(r'[（(]', item)[0].strip()
            if item and len(item) <= 40 and item not in products:
                products.append(item)

    # 2. Pattern: 包括A、B、C等 / 包括A、B、C的
    if not products:
        m = re.search(r'包括([^，。；]+?)(?:等|的|$)', cleaned)
        if m:
            items = re.split(r'[、，]', m.group(1))
            for item in items:
                item = item.strip()
                item = re.split(r'[（(]', item)[0].strip()
                if item and len(item) <= 40 and item not in products:
                    products.append(item)

    # 3. Parenthetical lists explicitly marked by 包括
    if not products:
        m = re.search(r'包括[^(（]*[（(]([^)）]+)[)）]', cleaned)
        if m:
            items = re.split(r'[、，]', m.group(1))
            for item in items:
                item = item.strip()
                if item and len(item) <= 40 and item not in products:
                    products.append(item)

    return products


def main():
    with open(LAYOUT_PATH, 'r', encoding='utf-8') as f:
        pages = f.read().split('\f')

    # Main table: PDF pages 10-92 (0-indexed 9-91)
    main_text = '\n'.join(pages[9:92])
    categories = parse_categories(main_text)
    print(f'Parsed {len(categories)} category entries from main table')

    # Save intermediate categories
    with open(JSON_PATH, 'w', encoding='utf-8') as f:
        json.dump(categories, f, ensure_ascii=False, indent=2)
    print(f'Saved categories to {JSON_PATH}')

    rows = build_tree(categories)
    print(f'Built {len(rows)} 小类 rows')

    # Extract products per row
    for row in rows:
        products = extract_products(row['描述'])
        if products:
            row['产品'] = '、'.join(products)

    # Flatten: one row per product (like HTML), or one row per 小类 with products in cell
    flat_rows = []
    for row in rows:
        products = row['产品'].split('、') if row['产品'] else ['']
        for prod in products:
            flat_rows.append({
                '门类': row['门类'],
                '大类': row['大类'],
                '中类': row['中类'],
                '小类': row['小类'],
                '说明': row['说明'],
                '描述': row['描述'],
                '产品': prod,
            })

    df = pd.DataFrame(flat_rows)
    df.to_excel(EXCEL_PATH, index=False, sheet_name='行业产品表')
    print(f'Saved {len(flat_rows)} flat rows to {EXCEL_PATH}')

    # Stats
    print('\nStats:')
    print(f'  Unique 小类: {len(rows)}')
    print(f'  Flat rows: {len(flat_rows)}')
    print(f'  小类 with non-empty description: {sum(1 for r in rows if r["描述"])}')
    print(f'  小类 with products: {sum(1 for r in rows if r["产品"])}')


if __name__ == '__main__':
    main()
