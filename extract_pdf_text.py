import pdfplumber
import json
import re

PDF_PATH = '/Users/admin/202607/zstp/国民经济行业分类.pdf'
OUTPUT_PATH = '/Users/admin/202607/zstp/pdf_pages_raw.jsonl'

def extract_pages(start_page=1, end_page=30):
    with pdfplumber.open(PDF_PATH) as pdf, open(OUTPUT_PATH, 'w', encoding='utf-8') as out:
        for i in range(start_page - 1, min(end_page, len(pdf.pages))):
            page = pdf.pages[i]
            text = page.extract_text()
            out.write(json.dumps({
                'page_no': i + 1,
                'text': text or ''
            }, ensure_ascii=False) + '\n')

if __name__ == '__main__':
    extract_pages(1, 30)
    print(f'Extracted pages 1-30 to {OUTPUT_PATH}')
