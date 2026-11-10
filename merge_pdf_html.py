"""
Merge PDF hierarchy/descriptions with HTML product lists.
Produces 国民经济行业分类_merged.xlsx matching 生产力3.html structure.
"""
import json
import pandas as pd

PDF_JSON = '/Users/admin/202607/zstp/国民经济行业分类_parsed.json'
HTML_JSON = '/Users/admin/202607/zstp/html_groupdata.json'
OUTPUT = '/Users/admin/202607/zstp/国民经济行业分类_merged.xlsx'


def load_pdf_rows():
    with open(PDF_JSON, 'r', encoding='utf-8') as f:
        categories = json.load(f)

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
                '小类_code': cat['code'],
                '小类_name': cat['name'],
                '小类': f"{cat['code']} {cat['name']}".strip(),
                '说明': '',
                'pdf描述': cat.get('description', '').strip(),
            })
    return rows


def normalize_name(name):
    """Normalize parentheses, whitespace, and case for matching."""
    name = name.replace('（', '(').replace('）', ')')
    name = name.replace('，', ',').replace('、', ',')
    name = ' '.join(name.split())
    return name.lower()


def main():
    pdf_rows = load_pdf_rows()
    with open(HTML_JSON, 'r', encoding='utf-8') as f:
        html_groups = json.load(f)

    # Build name -> html data index with multiple lookup keys
    html_by_name = {}
    for gid, g in html_groups.items():
        name = g['xiaolei_name']
        # Exact name
        html_by_name[name] = g
        # Normalized name
        html_by_name[normalize_name(name)] = g
        # If name contains space, also index the last part (actual category name)
        if ' ' in name:
            last_part = name.split()[-1]
            html_by_name[last_part] = g
            html_by_name[normalize_name(last_part)] = g

    flat_rows = []
    matched = 0
    unmatched = []
    for row in pdf_rows:
        name = row['小类_name']
        # Try exact match first, then normalized, then last part
        html = html_by_name.get(name)
        if not html:
            html = html_by_name.get(normalize_name(name))
        if not html and ' ' in name:
            html = html_by_name.get(name.split()[-1])
            if not html:
                html = html_by_name.get(normalize_name(name.split()[-1]))
        if html:
            matched += 1
            description = html['description'].replace(row['小类_name'], '', 1).strip()
            shuoming = html.get('shuoming', '')
            products = html['products']
            if products:
                for prod in products:
                    flat_rows.append({
                        '门类': row['门类'],
                        '大类': row['大类'],
                        '中类': row['中类'],
                        '小类': row['小类'],
                        '说明': shuoming,
                        '描述': description,
                        '产品': prod,
                    })
            else:
                flat_rows.append({
                    '门类': row['门类'],
                    '大类': row['大类'],
                    '中类': row['中类'],
                    '小类': row['小类'],
                    '说明': shuoming,
                    '描述': description,
                    '产品': '',
                })
        else:
            unmatched.append(name)
            # Use PDF-only data
            flat_rows.append({
                '门类': row['门类'],
                '大类': row['大类'],
                '中类': row['中类'],
                '小类': row['小类'],
                '说明': '',
                '描述': row['pdf描述'],
                '产品': '',
            })

    df = pd.DataFrame(flat_rows)
    df.to_excel(OUTPUT, index=False, sheet_name='行业产品表')
    print(f'Saved {len(flat_rows)} rows to {OUTPUT}')
    print(f'Matched {matched}/{len(pdf_rows)} PDF 小类 with HTML groups')
    print(f'Unmatched ({len(unmatched)}): {unmatched[:20]}')

    # Stats
    print('\nStats:')
    print(f'  Total flat rows: {len(flat_rows)}')
    print(f'  Rows with products: {len(df[df["产品"] != ""])}')
    print(f'  Unique 小类: {df["小类"].nunique()}')


if __name__ == '__main__':
    main()
