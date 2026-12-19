"""Постраничная память PDF. Область доступа определяется вложениями диалога."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def convert(command):
    return subprocess.run(command, check=True, timeout=60, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE).stdout


class Document:
    def __init__(self, folder, filename, pages):
        self.folder = folder
        self.filename = filename
        self.pages = pages

    @classmethod
    def load(cls, root, origin, sid, attachment, download):
        namespace = hashlib.sha256(origin.encode()).hexdigest()[:24]
        folder = Path(root) / 'pdf' / namespace / str(int(sid)) / str(int(attachment['id']))
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        index = folder / 'pages.json'
        if not index.exists():
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                pdf = Path(temp) / 'source.pdf'
                pdf.write_bytes(download(attachment['id'])[0])
                raw = convert(['pdftotext', '-layout', '-enc', 'UTF-8', str(pdf), '-'])
                pages = raw.decode('utf-8').split('\f')
                if pages and not pages[-1].strip():
                    pages.pop()
                if not pages:
                    raise ValueError('не удалось определить страницы PDF')
                # Сохраняем подписи и разделители строк, убираем поля листа.
                pages = ['\n'.join(' '.join(s.split()) for s in p.splitlines() if s.strip())
                         for p in pages]
                pending = Path(temp) / 'pages.json'
                pending.write_text(json.dumps(pages, ensure_ascii=False), encoding='utf-8')
                os.replace(pdf, folder / 'source.pdf')
                os.replace(pending, index)
        return cls(folder, attachment['filename'], json.loads(index.read_text(encoding='utf-8')))

    def overview(self, budget):
        complete = '\n'.join(f'PDF стр. {i}: {p}' for i, p in enumerate(self.pages, 1))
        if len(complete) <= budget:
            return complete
        width = max(0, min(1400, budget // len(self.pages) - 24))
        lines = []
        for number, page in enumerate(self.pages, 1):
            if len(page) <= width:
                snippet = page
            elif width >= 12:
                tail = width // 3
                snippet = page[:width-tail] + ' … ' + page[-tail:]
            else:
                snippet = ''
            lines.append(f'PDF стр. {number}: {snippet or "см. изображение страницы"}')
        return '\n'.join(lines)[:budget]

    def read(self, number, offset, vision):
        if not 1 <= number <= len(self.pages) or offset < 0:
            raise ValueError('неверная страница или смещение')
        page = self.pages[number-1]
        end = offset + 5000
        result = dict(filename=self.filename, page=number, text=page[offset:end],
                      next_offset=end if end < len(page) else None)
        image = None
        if vision:
            with tempfile.TemporaryDirectory(dir=self.folder) as temp:
                prefix = Path(temp) / 'page'
                convert(['pdftoppm', '-f', str(number), '-l', str(number), '-scale-to',
                         '2100', '-singlefile', '-jpeg', str(self.folder/'source.pdf'), str(prefix)])
                data = base64.b64encode(prefix.with_suffix('.jpg').read_bytes()).decode()
                image = {'filename': f'{self.filename}, PDF стр. {number}',
                         'data_url': 'data:image/jpeg;base64,' + data}
        return result, image

    def search(self, query):
        terms = [t.casefold() for t in re.findall(r'\w+', query)][:12]
        hits = []
        for number, page in enumerate(self.pages, 1):
            folded = page.casefold()
            positions = [folded.find(t) for t in terms if t in folded]
            if positions:
                pos = min(positions)
                hits.append((len(positions), number, page[max(0,pos-100):pos+240]))
        return [{'page': n, 'excerpt': s} for _, n, s in sorted(hits,key=lambda h:(-h[0],h[1]))[:12]]


PDF_TOOL = {'type':'function', 'function':{
    'name':'inspect_pdf', 'description':'Поиск по всем страницам PDF диалога или чтение конкретной страницы. Для планов и разрезов запроси image=true.',
    'parameters':{'type':'object','properties':{
        'attachment_id':{'type':'integer'},'query':{'type':'string'},
        'page':{'type':'integer','minimum':1},'offset':{'type':'integer','minimum':0},
        'image':{'type':'boolean'}},'required':['attachment_id']}}}
