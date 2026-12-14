"""Local source readers. Coordinates and page numbers refer to the physical PDF."""
from pathlib import Path
import hashlib, html.parser, json, os, re, shutil, subprocess, tempfile, unicodedata, zipfile
import xml.etree.ElementTree as ET
from collections import Counter

def norm(x):
    return ' '.join(unicodedata.normalize('NFC', str(x)).replace('\xad','').split())

def digest(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(1<<20), b''):
            h.update(chunk)
    return h.hexdigest()

def run(args, timeout=40):
    c = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if c.returncode:
        raise ValueError(c.stderr.decode('utf8','replace')[:350] or 'reader failed')
    return c.stdout

def render(p, page, dest):
    if shutil.which('pdftoppm'):
        run(['pdftoppm','-f',str(page),'-l',str(page),'-singlefile','-scale-to','2000','-png',str(p),str(dest)])
    else:
        import fitz
        with fitz.open(p) as doc:
            if doc.needs_pass:raise ValueError('encrypted PDF')
            if not 1<=page<=len(doc):raise ValueError('page outside document')
            doc[page-1].get_pixmap(matrix=fitz.Matrix(2,2)).save(str(dest)+'.png')
    return Path(str(dest)+'.png')

def ocr(p, page, work):
    if not shutil.which('tesseract'):
        raise ValueError('OCR unavailable')
    with tempfile.TemporaryDirectory(dir=work) as td:
        q = render(p,page,Path(td)/'scan') if p.suffix.lower()=='.pdf' else p
        return run(['tesseract',str(q),'stdout','-l',os.environ.get('PAPER_LANG','eng')],25).decode('utf8','replace')

def bbox(node):
    return [round(float(node.get(k)),1) for k in ('xMin','yMin','xMax','yMax')]

def poppler(p):
    data = run(['pdftotext','-enc','UTF-8','-bbox-layout',str(p),'-'],90)
    root = ET.fromstring(re.sub(rb'[\x00-\x08\x0b\x0c\x0e-\x1f]',b'',data))
    for page in root.findall('.//{*}page'):
        blocks = []
        for b in page.iterfind('.//{*}block'):
            lines = [(bbox(l),norm(' '.join(w.text or '' for w in l))) for l in b.findall('{*}line')]
            if lines:
                blocks.append((bbox(b),lines))
        yield float(page.get('width')),float(page.get('height')),blocks

def mupdf(p):
    import fitz
    with fitz.open(p) as doc:
        if doc.needs_pass:
            raise ValueError('encrypted PDF')
        for page in doc:
            blocks=[]
            for b in page.get_text('dict',flags=0)['blocks']:
                lines=[(list(l['bbox']),norm(''.join(s['text'] for s in l['spans']))) for l in b.get('lines',[])]
                if lines:
                    blocks.append((list(b['bbox']),lines))
            yield page.rect.width,page.rect.height,blocks

def combine(lines):
    text=''
    for _,t in lines:
        if text.endswith('-') and t[:1].islower():
            text=text+t
        elif text and re.search('[一-鿿]$',text) and re.match('[一-鿿]',t):
            text+=t
        else:
            text+=' '+t
    return norm(text)

def ordered(w,h,blocks):
    # Establish two-column flow only with substantial prose on BOTH sides.
    mid=w*.5
    def side(b):
        x,y,r,z=b[0]
        return 0 if r<=mid+.012*w else 1 if x>=mid-.012*w else 2
    mass=[sum(len(combine(l)) for box,l in blocks if side((box,l))==s and
              box[2]-box[0]>.24*w) for s in (0,1,2)]
    dual=min(mass[:2])>220 and mass[2]<max(mass[:2])
    # A centered title and author band can be narrower than the body.
    top=min((b[1] for b,l in blocks if side((b,l))!=2 and b[2]-b[0]>.26*w and len(l)>2),default=0)
    cutoff=max((b[3] for b,l in blocks if dual and b[3]<min(top,.32*h)
                and b[0]<.38*w and b[2]>.62*w),default=0)
    # Group isolated cells on the same baseline. Preserve their original boxes.
    lanes={}
    for b in blocks:
        lanes.setdefault(side(b) if dual else 0,[]).append(b)
    rows=[]
    for lane,items in lanes.items():
        prev=None
        for box,lines in sorted(items,key=lambda b:(b[0][1],b[0][0])):
            if len(lines)==1 and prev and abs(box[1]-prev[0][1])<=2.6 and len(prev[1])==1:
                old,content=prev
                items2=sorted([content[0],lines[0]], key=lambda x:x[0][0])
                old[0]=min(old[0],box[0])
                old[2]=max(old[2],box[2])
                old[3]=max(old[3],box[3])
                content[0]=(old,' | '.join(t for _,t in items2))
            else:
                prev=([*box],list(lines))
                rows.append((lane,*prev))
    # Full-width blocks divide the page into reading bands.
    breaks=sorted(b[1] for s,b,l in rows if s==2 and b[2]-b[0]>.58*w)
    def order(row):
        s,b,l=row
        if cutoff and b[1]<cutoff:return -1,0,b[1],b[0]
        return sum(y<=b[1]+1 for y in breaks), (-1 if s==2 and b[2]-b[0]>.58*w else s),b[1],b[0]
    return dual, sorted(rows,key=order)

def plain(text, loc='', mode='text'):
    for i,line in enumerate(text.splitlines(),1):
        if norm(line):
            yield dict(text=norm(line),location=loc+'L'+str(i),mode=mode)

def pdf(p,work,warnings,ocr_limit):
    try:
        pages=list(poppler(p))
        mode='poppler'
    except Exception as e:
        if 'password' in str(e).lower() or 'permission' in str(e).lower():
            raise
        try:
            pages=list(mupdf(p))
            mode='pymupdf'
        except Exception as e2:
            raise ValueError(str(e)+' / '+str(e2))
    layouts=[]
    if mode=='poppler':
        try:
            layouts=run(['pdftotext','-layout','-enc','UTF-8',str(p),'-'],45).decode('utf8','replace').split('\f')
        except Exception as e:
            warnings.append('layout unavailable '+str(e)[:120])
    edges=Counter()
    words=Counter()
    for w,h,bs in pages:
        edges.update({combine(l) for b,l in bs if b[3]<.09*h or b[1]>.91*h})
        words.update(re.findall(r'\b[A-Za-z]{4,}\b', ' '.join(t for _,ls in bs for _,t in ls).lower()))
    for n,(w,h,bs) in enumerate(pages,1):
        dual,rows=ordered(w,h,bs)
        if dual:
            warnings.append(f'p{n} two columns, check transitions')
        count=sum(len(combine(l)) for _,_,l in rows)
        if count<65:
            warnings.append(f'p{n} sparse text, inspect image')
            if ocr_limit>0:
                ocr_limit-=1
                try:
                    t=ocr(p,n,work)
                    if len(norm(t))>count:
                        for row in plain(t,mode='ocr'):
                            yield dict(row,page=n)
                        continue
                except Exception as e:
                    warnings.append(f'p{n} {e}')
        for lane,box,lines in rows:
            t=combine(lines)
            if not t:
                continue
            edge=(box[3]<.09*h or box[1]>.91*h)
            noise=edge and (edges[t]>=max(3,len(pages)*.45) or t.isdigit())
            if '\ufffd' in t or '(cid:' in t:
                warnings.append(f'p{n} encoding damage')
            group=[]
            for line in lines:
                if group and len(combine(group))+len(line[1])>850:
                    yield block(group,n,mode,lane,dual,noise,words)
                    group=[]
                group.append(line)
            if group:
                yield block(group,n,mode,lane,dual,noise,words)
        # Secondary physical rows link headers/values when PDF blocks are column-major.
        if n<=len(layouts) and re.search(r'(?im)^\s*(table|表)\s*[\dIVXS]+',layouts[n-1]):
            for lineno,line in enumerate(layouts[n-1].splitlines(),1):
                if re.search(r'\S {3,}\S',line) and len(norm(line))>4:
                    yield dict(text=norm(re.sub(' {3,}',' | ',line.strip())),page=n,
                               mode='layout',location=f'layout L{lineno}')

def block(lines,n,mode,lane,dual,noise,words):
    box=[round(f(l[0][i] for l in lines),1) for i,f in enumerate([min,min,max,max])]
    original=combine(lines)
    ls=list(lines)
    for i in range(1,len(ls)):
        a=re.search(r'([A-Za-z]+)-$',ls[i-1][1])
        b=re.match(r'([a-z]+)',ls[i][1])
        if a and b and words[(a[1]+b[1]).lower()]:
            ls[i-1]=(ls[i-1][0],ls[i-1][1][:-1]+'\u2060')
    text=combine(ls).replace('\u2060 ','')
    return dict(text=text,**({'raw':original} if original!=text else {}),page=n,bbox=box,mode=mode,location='xy '+','.join(map(str,box)),
                column=('L','R','wide')[lane] if dual else '-',margin=noise)

class HTML(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.data=[]
        self.hidden=0
    def handle_starttag(self,k,attrs):
        if k in ('script','style'):
            self.hidden+=1
        if k in ('p','li','br','tr','div','section','article','figcaption'):
            self.data.append('\n')
        if re.fullmatch('h[1-6]',k):
            self.data.append('\n'+'#'*int(k[1])+' ')
    def handle_endtag(self,k):
        if k in ('script','style'):
            self.hidden=max(0,self.hidden-1)
        if k.startswith('h') or k in ('p','tr'):
            self.data.append('\n')
    def handle_data(self,d):
        if not self.hidden:
            self.data.append(d)

def strings(obj,path='$'):
    if isinstance(obj,dict):
        for k,v in obj.items():
            yield from strings(v,path+'.'+k)
    elif isinstance(obj,list):
        for i,v in enumerate(obj):
            yield from strings(v,f'{path}[{i}]')
    elif obj is not None:
        yield from plain(str(obj),path+' / ')

def read(p,work,warnings,limit):
    ext=p.suffix.lower()
    if ext=='.pdf':
        yield from pdf(p,work,warnings,limit)
    elif ext in ('.png','.jpg','.jpeg','.tif','.tiff'):
        warnings.append('OCR only, verify image')
        yield from plain(ocr(p,1,work),mode='ocr')
    elif ext=='.docx':
        with zipfile.ZipFile(p) as z:
            root=ET.fromstring(z.read('word/document.xml'))
        for i,para in enumerate(root.iterfind('.//{*}p'),1):
            text=''.join(t.text or '' for t in para.iterfind('.//{*}t'))
            style=para.find('.//{*}pStyle')
            if style is not None and re.search('heading|标题',str(style.attrib),re.I):
                text='# '+text
            yield from plain(text,f'¶{i} / ')
    elif ext in ('.txt','.md','.markdown','.html','.htm','.csv','.tsv','.tex','.json','.jsonl','.xml'):
        t=p.read_text(encoding='utf-8-sig')
        if ext=='.json':
            yield from strings(json.loads(t))
            return
        if ext in ('.html','.htm'):
            parser=HTML()
            parser.feed(t)
            t=''.join(parser.data)
            warnings.append('HTML lines refer to parsed text')
        yield from plain(t)
    else:
        raise ValueError('unsupported format, inspect manually')

def level(t):
    t=t.replace(' | ',' ')
    md=re.match(r'^(#{1,6})\s+',t)
    if md:
        return len(md[1])
    if len(t)>95 or re.search(r'[。！？;；]|[.,:]$',t):
        return 0
    if re.fullmatch(r'abstract|introduction|background|related work|materials( and methods)?|methods?|results?( and discussion)?|discussion|limitations?|conclusions?|references|appendix.*|acknowledg(e)?ments?|supplementary material|摘要|引言|背景|方法|讨论|结果|结论|局限性|参考文献|致谢|附录.*',t,re.I):
        return 1
    m=re.match(r'^(\d{1,2}(?:\.\d{1,2})*|[A-Z]\.\d+|[IVX]+)[.)、]?\s+(?:\|\s*)?([A-Z一-鿿].*)$',t)
    if m and len(m[2].split())<=11 and not re.search(r'\d\s*[|%]',t):
        return 1+m[1].count('.')
    if re.match(r'^(第.{1,4}[章节]|[一二三四五六七八九十]+、|[A-Z]\.\s+[A-Z])',t):
        return 1
    return 0

def index(root,work,files,limit):
    rows=[]
    docs=[]
    for j,p in enumerate(files,1):
        did=f'D{j}'
        doc=dict(id=did,file=p.relative_to(root).as_posix(),warnings=[])
        docs.append(doc)
        stack={}
        try:
            doc['sha256']=digest(p)
            for row in read(p,work,doc['warnings'],limit):
                t=row['text']
                chunks=[t[k:k+1200] for k in range(0,len(t),1200)]
                for k,chunk in enumerate(chunks):
                    key=f'{did}.{len(rows)+1}'
                    depth=0 if row.get('margin') or row['mode']=='layout' or (row.get('page') and (chunk.startswith('#') or chunk=='method')) else level(chunk)
                    if depth:
                        stack={d:v for d,v in stack.items() if d<depth}
                        stack[depth]=(key,chunk.lstrip('# ').replace(' | ',' '))
                    sec=' › '.join(v for _,v in stack.values()) or 'front'
                    kind='layout' if row['mode']=='layout' else 'heading' if depth else 'margin' if row.get('margin') else 'caption' if re.match(r'^(Fig(?:ure)?\.?|Table|图|表|Algorithm)\s*\d+\s*[:.：]',chunk,re.I) else 'body'
                    rows.append(dict(row,id=key,text=chunk,part=k+1,doc=did,section=sec,kind=kind,
                                     sid=list(stack.values())[-1][0] if stack else did))
        except Exception as e:
            doc['warnings'].append(str(e)[:360])
            doc['error']=True
        doc['warnings']=list(dict.fromkeys(doc['warnings']))
        doc['blocks']=sum(r['doc']==did for r in rows)
    return docs,rows
