"""Parse 生产力3.html groupData into a structured JSON."""
import re
import json
import os

HTML_PATH = '/Users/admin/202607/zstp/生产力3.html'
OUTPUT_PATH = '/Users/admin/202607/zstp/html_groupdata.json'
PDF_JSON = '/Users/admin/202607/zstp/国民经济行业分类_parsed.json'


def load_zhonglei_names():
    names = set()
    if not os.path.exists(PDF_JSON):
        return names
    with open(PDF_JSON, 'r', encoding='utf-8') as f:
        categories = json.load(f)
    for cat in categories:
        if cat.get('level') == 'zhonglei':
            names.add(cat.get('name', '').strip())
    return names


def parse_groupdata():
    with open(HTML_PATH, 'r', encoding='utf-8') as f:
        for line in f:
            if 'const groupData = ' in line:
                start = line.find('{')
                depth = 0
                in_string = False
                escape = False
                end = -1
                for j, ch in enumerate(line[start:], start):
                    if escape:
                        escape = False
                        continue
                    if ch == '\\\\':
                        escape = True
                        continue
                    if ch == '"':
                        in_string = not in_string
                        continue
                    if not in_string:
                        if ch == '{':
                            depth += 1
                        elif ch == '}':
                            depth -= 1
                            if depth == 0:
                                end = j
                                break
                json_str = line[start:end+1]
                data = json.loads(json_str)
                return data
    return {}


def split_group_text(text, zhonglei_names=None):
    """Split groupData value into 小类 name, 说明, description and product list.

    Two observed formats:
      1. "name ◇ description\n—product1; ... product1 product2 ..."
      2. "说明 name $description\n◇ breakdown\n—product1; ... product1 product2 ..."
    """
    zhonglei_names = zhonglei_names or set()

    # Determine format and split name from the rest
    if '$' in text:
        # Format 2: everything before the first $ is "说明 名称 "
        marker_idx = text.find('$')
        left = text[:marker_idx]
        rest = text[marker_idx + 1:]
        m = re.match(r'^(.*?)\s+(\S+?)\s*$', left.strip())
        if m:
            shuoming = m.group(1).strip()
            xiaolei_name = m.group(2).strip()
        else:
            shuoming = ''
            xiaolei_name = left.strip()
    else:
        # Format 1: "名称 ◇ 描述..."
        marker_idx = text.find('◇')
        if marker_idx != -1:
            xiaolei_name = text[:marker_idx].strip()
            rest = text[marker_idx + 1:]
        else:
            xiaolei_name = text.strip()
            rest = ''
        shuoming = ''

    # The product list is the whitespace-separated tail after the last
    # sentence terminator in the rest of the text.
    last_term = max(rest.rfind('。'), rest.rfind('；'))
    if last_term != -1:
        description = rest[:last_term + 1].strip()
        tail = rest[last_term + 1:].strip()
    else:
        description = rest.strip()
        tail = ''

    products = []
    for token in tail.split():
        if token in zhonglei_names:
            continue
        if token:
            products.append(token)

    return {
        'xiaolei_name': xiaolei_name,
        'shuoming': shuoming,
        'description': description,
        'products': products,
    }


def main():
    data = parse_groupdata()
    zhonglei_names = load_zhonglei_names()
    parsed = {}
    for gid, text in data.items():
        parsed[gid] = split_group_text(text, zhonglei_names)

    with open(OUTPUT_PATH, 'w', encoding='utf-8') as f:
        json.dump(parsed, f, ensure_ascii=False, indent=2)
    print(f'Parsed {len(parsed)} groups to {OUTPUT_PATH}')

    for gid in list(parsed.keys())[:5]:
        print(gid, parsed[gid])


if __name__ == '__main__':
    main()
