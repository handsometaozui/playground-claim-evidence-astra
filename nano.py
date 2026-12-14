"""Claim Evidence — incremental atomic claims with checked evidence selectors."""
from pathlib import Path
import sys,re,os,json,argparse,hashlib,io,csv
from collections import defaultdict,Counter
sys.dont_write_bytecode=True
# Isolated Python and PYTHONSAFEPATH omit the script's own directory.
sys.path.insert(0,str(Path(__file__).resolve().parent))
from contract import load,save,dump,spec,expand,schema_issues
from source import index,digest,norm,strings,run,render
from graph import attach,serialize,RELATIONS,VERSION,fingerprint

def need(ok,msg):
    if not ok:raise ValueError(msg)

def unique(items):
    obj={}
    for k,v in items:
        need(k not in obj,'duplicate JSON key '+k)
        obj[k]=v
    return obj

def rawhash(t):return hashlib.sha256(t.encode('utf8')).hexdigest()
def clean(t):return norm(t).casefold()
def fmt(r):
    loc='p'+str(r['page']) if 'page' in r else r['location']
    return f"{r['id']} {loc} {r['section']} [{r['kind']}] {r['text']}"

def scan(args):
    case=load(inp/'case.json',{})
    need(not state.exists() or args.reset,'Existing project. Use find, put or scan --reset.')
    contract=case.get('output_contract',{})
    cid=case.get('case_id',case.get('id'))
    selected=sorted(p for p in inp.rglob('*') if p.is_file() and p.resolve().is_relative_to(inp.resolve())
                    and not p.is_symlink() and p not in (inp/'case.json',inp/'task.md'))
    if args.files:
        selected=[p for p in selected if p.relative_to(inp).as_posix() in args.files]
        need(len(selected)==len(set(args.files)),'unknown input in --files')
    for k in args.inline:need(k in case,'unknown inline field '+k)
    print('case',cid,'contract',dump(contract)[:3500])
    save(out/'result.json',{**spec(contract),'case_id':cid,'status':'partial','reason':'Reading sources'})
    docs,rows=index(inp,work,selected,args.ocr)
    for k in args.inline:
        d='D'+str(len(docs)+1)
        count=len(rows)
        for r in strings(case[k],'$.'+k):
            rows.append(dict(r,id=d+'.'+str(len(rows)+1),doc=d,kind='body',section=k,sid=d))
        docs.append(dict(id=d,file='case.json',field=k,sha256=digest(inp/'case.json'),blocks=len(rows)-count,warnings=[]))
    for r in rows:
        if r['kind']=='layout':r['section']='Physical layout p'+str(r['page'])
    s=dict(case_id=cid,contract=contract,docs=docs,metadata={},claims={},fields={},limits=[],changes=[],
           reason='Extraction pending',status='partial',coverage={},index_hash=fingerprint(rows),
           inputs={k:digest(inp/k) for k in ['case.json','task.md'] if (inp/k).exists()})
    save(work/'blocks.json',rows)
    save(work/'blocks.txt','\n'.join(fmt(r) for r in rows)+'\n')
    save(work/'fields.json',spec(contract))
    save(state,s)
    build(s,rows,True)
    for d in docs:
        print(d['id'],d['file'],d['blocks'],'blocks',d['warnings'][:6])
        for r in [r for r in rows if r['doc']==d['id']][:3]:print(fmt(r)[:190])
    for r in [r for r in rows if r['kind'] in ('heading','caption')][:55]:print(fmt(r)[:135])
    print('See',work/'blocks.txt','for complete index')

def find(args,s,rows):
    if args.cmd=='page':
        doc=next((d for d in s['docs'] if d['id']==args.doc),None)
        need(doc is not None,'unknown document '+args.doc)
        p=inp/doc['file']
        need(args.page>0 and p.suffix.lower()=='.pdf','positive page and PDF required')
        try:
            if args.layout:print(run(['pdftotext','-layout','-f',str(args.page),'-l',str(args.page),str(p),'-']).decode('utf8','replace'))
            else:print(render(p,args.page,work/f'{args.doc}-p{args.page}'))
        except Exception as exc:
            raise ValueError(f"{doc['file']} page {args.page} unavailable ({type(exc).__name__}: {str(exc)[:280]}). Inspect scan warnings, record unreadable if unresolved.") from exc
        return
    candidates=set()
    for i,r in enumerate(rows):
        if args.ids and r['id'] not in args.ids:continue
        if args.doc and r['doc']!=args.doc:continue
        if args.page and r.get('page') not in args.page:continue
        if args.section and not re.search(args.section,r['section'],re.I):continue
        if args.query and not re.search(args.query,r['text'],re.I):continue
        if args.results and not re.search(r'\d[%％]|improv|significan|increase|decrease|compared|achiev|outperform|however|suggest|did not|only |结果|表明|显著|升高|低于|相关|降低|未见|局限',r['text'],re.I):continue
        for j in range(max(0,i-args.around),min(len(rows),i+args.around+1)):
            if rows[j]['doc']==r['doc']:candidates.add(j)
    for i in sorted(candidates)[args.start:args.start+args.limit]:print(fmt(rows[i]))
    print(len(candidates),'matching blocks including context')

def locate(ref,blocks):
    if isinstance(ref,str):
        k,sep,q=ref.partition('::')
        ref={'block':k}
        if sep:ref['quote']=q
    need(isinstance(ref,dict),'use block::quote or object')
    k=ref.get('block')
    need(k in blocks,'unknown block '+str(k))
    r=blocks[k]; text=r['text']
    quote=norm(ref.get('quote',text))
    need(quote and quote in text,'quote mismatch at '+k)
    hits=[m.start() for m in re.finditer(re.escape(quote),text)]
    need(len(hits)==1 or 'occurrence' in ref,'repeated quote at '+k+', set occurrence')
    which=ref.get('occurrence',1)
    need(isinstance(which,int) and 1<=which<=len(hits),'bad occurrence')
    a=hits[which-1]; b=a+len(quote)
    role=ref.get('role','support')
    need(role in ('support','context','counter','metadata','method'),'bad role '+str(role))
    e={k:r[k] for k in ('doc','section','kind','mode','location','page','bbox','column','part') if k in r}
    e.update(block=k,quote=quote,start=a,end=b,prefix=text[max(0,a-40):a],suffix=text[b:b+40],
             block_sha256=rawhash(text),role=role,locator=norm(ref.get('locator') or ''),use=norm(ref.get('use') or ''))
    e['id']=k+'@'+str(a)+'-'+str(b)
    return e

def amend(s,b):
    need(isinstance(b,dict),'expected JSON object')
    allowed={'metadata','claims','remove','fields','status','reason','limits','change','coverage'}
    need(set(b)<=allowed,'unknown top-level keys '+str(set(b)-allowed))
    seen=set(); delta=[]
    for k in b.get('remove',[]):
        need(k in s['claims'],'cannot remove '+k)
        delta.append({'id':k,'old':fingerprint(s['claims'].pop(k))})
    for c in b.get('claims',[]):
        k=c['id']
        need(isinstance(k,str) and re.fullmatch(r'[\w.-]+',k) and k not in seen,'duplicate or invalid id '+str(k))
        seen.add(k)
        old=s['claims'].get(k)
        if c!=old:
            delta.append({'id':k,'old':fingerprint(old) if old else None,'new':fingerprint(c)})
            s['claims'][k]=c
    for k,v in b.get('metadata',{}).items():
        need(k in {d['id'] for d in s['docs']} and isinstance(v,dict),'unknown document '+k)
        s['metadata'].setdefault(k,{}).update(v)
    s['fields'].update(b.get('fields',{}))
    s['coverage'].update(b.get('coverage',{}))
    if 'limits' in b:
        need(isinstance(b['limits'],list) and all(isinstance(x,str) for x in b['limits']),'limits must be string array')
        s['limits']=b['limits']
    s['status']=b.get('status','partial')
    need(s['status'] in ('partial','success','unable','refused'),'bad status')
    s['reason']=b.get('reason','' if s['status']=='success' else 'Work in progress')
    s['changes'].append(dict(revision=len(s['changes'])+1,message=b.get('change',''),delta=delta,
        metadata=list(b.get('metadata',{})),fields=list(b.get('fields',{})),coverage=list(b.get('coverage',{}))))

NUMBER=re.compile(r'(?<![A-Za-z0-9.])[<>≤≥±−+-]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?\s*[%％]?')
def numbers(t):
    return {re.sub(r'[\s,]','',v).replace('−','-').replace('％','%') for v in NUMBER.findall(t)}

def documents(s,blocks,errors,warnings):
    docs={}
    for rec in s['docs']:
        d=rec['id']
        src={k:rec[k] for k in ['id','file','sha256','field'] if k in rec}
        m=s['metadata'].get(d,{})
        for k in ['title','year','version','identifier','dataset','missing']:src[k]=m.get(k)
        src['authors']=m.get('authors') or []
        need(isinstance(src['authors'],list),'authors must be a list')
        src['metadata_evidence']=[]
        for ref in m.get('refs',[]):
            try:
                e=locate(ref,blocks)
                need(e['doc']==d,'wrong metadata document')
                e['role']='metadata'
                src['metadata_evidence'].append(e)
            except ValueError as err:errors.append(d+' metadata '+str(err))
        if m.get('locator'):src['metadata_locator']=m['locator']
        anchors=clean(' '.join(e['quote'] for e in src['metadata_evidence']))
        for k in ('year','identifier','version'):
            if src[k] and clean(src[k]) not in anchors and not m.get('locator'):
                warnings.append(d+' verify '+k+' against a metadata source')
        missing=[k for k in ('title','authors','year','version','identifier','dataset') if not src[k]]
        if missing and not m.get('missing'):warnings.append(d+' specify unavailable metadata: '+','.join(missing))
        if not src['metadata_evidence'] and not m.get('locator'):warnings.append(d+' no metadata locator')
        if rec.get('error') or not rec['blocks']:warnings.append(d+' unreadable, see scan log')
        docs[d]=src
    return docs

def check_one(c,blocks,docs,case_id):
    for k in ('statement','subject','relation','object','scope','confidence','why'):
        need(isinstance(c.get(k),str) and c[k].strip(),'missing '+k)
    need(c['relation'] in RELATIONS,'unknown relation '+c['relation'])
    if c['relation']=='reports':need(c.get('relation_label'),'specify relation_label')
    need(c['confidence'] in ('high','medium','low'),'confidence = high/medium/low')
    for k in ('subject_uri','object_uri'):
        if c.get(k):need(re.fullmatch(r'(?:https?://|urn:)[^\s<>"{}|^\\\x60]+',c[k]),'invalid '+k)
    basis=c.get('basis','direct')
    need(basis in ('direct','inferred','conflict'),'basis = direct/inferred/conflict')
    pol=c.get('polarity','positive')
    mod=c.get('modality','observed')
    need(pol in ('positive','negative','no_significant_difference','unclear'),'polarity invalid')
    need(mod in ('observed','possible','hypothesis','author_interpretation','definition','reported','uncertain','calculated'),'modality invalid')
    need(isinstance(c.get('refs'),list) and c['refs'],'no evidence')
    spans=[locate(r,blocks) for r in c['refs']]
    need(len({e['id'] for e in spans})==len(spans),'duplicate evidence selector')
    support=[e for e in spans if e['role']=='support']
    need(support,'need primary support')
    if basis=='conflict':
        need(any(e['role']=='counter' for e in spans) and c.get('uncertainty'),'cite both sides and explain conflict')
        need(c['confidence']!='high','unresolved conflict cannot be high')
    if basis=='inferred':
        need(c.get('derivation'),'give explicit inference or calculation')
        need(mod!='observed','inference cannot be observed')
    if c['relation'] in ('higher_than','lower_than','differs_from'):need(c.get('metric'),'comparison needs metric')
    text=' '.join(e['quote'] for e in spans if e['role'] not in ('counter','metadata'))
    primary=' '.join(e['quote'] for e in support)
    stated=' '.join(str(c.get(k,'')) for k in ('statement','subject','object','metric','value','scope','comparator','qualifiers'))
    extra=numbers(stated)-numbers(text)
    need(not extra or basis=='inferred','numbers not in supporting evidence '+str(sorted(extra)))
    flags=[]
    def flag(test,msg):
        if test:flags.append(msg)
    flag(extra,'recompute derived numbers '+str(sorted(extra)))
    flag(c.get('unit') and clean(c['unit']) not in clean(primary),'unit not in primary quote')
    flag(c.get('value') is not None and numbers(str(c['value']))-numbers(primary),'value only in context')
    flag(any(e['mode']=='ocr' for e in spans),'verify OCR on page')
    flag(any(e['kind']=='layout' and not e['locator'] for e in spans),'table needs row, column, caption locator')
    flag(any(e['kind'] in ('heading','margin') for e in support),'heading or margin as support')
    flag(any(len(e['quote'])>360 or len(e['quote'])<5 for e in support),'inspect evidence length')
    flag(len(spans)>1 and not all(e['use'] for e in spans),'explain contribution of each span')
    flag(re.search(r'[。；;].+|\b(?:and|whereas|while|but also)\b|并且|同时|且|以及',c['statement'],re.I),'split independent outcomes')
    flag(c['relation'] in ('causes','increases','decreases') and re.search(r'correlat|associat|observational|相关|关联',primary,re.I),'causal upgrade from association')
    flag(re.search(r'\b(?:may|might|suggest\w*|possibly|could)\b|可能|推测|或许',primary,re.I) and mod=='observed','hedge lost')
    flag(re.search(r'\b(?:not|no|never|without|failed to)\b|未发现|没有|无显著|不显著',primary,re.I) and pol=='positive','negation scope')
    flag(re.search(r'non[- ]?significant|not significant|no significant|差异不显著|无显著',primary,re.I)
         and pol!='no_significant_difference','non-significance is not equivalence')
    flag(c['relation']=='higher_than' and re.search('lower|below|小于|低于',primary,re.I) or
         c['relation']=='lower_than' and re.search('higher|above|大于|高于',primary,re.I),'check comparison direction')
    flag(clean(c['subject']) not in clean(text) and not any(clean(v) in clean(text) for v in c.get('aliases',[]) if v),'subject not literal, verify referent')
    flag(c.get('links') and not isinstance(c['links'],list),'links should be an array')
    if len(spans)>1:
        for e in spans:
            rest=' '.join(v['quote'] for v in spans if v!=e and v['role']!='counter')
            contribution=sorted((numbers(e['quote']) & numbers(stated))-numbers(rest))
            e['exclusive_numbers']=contribution
            if e['role']=='support' and e['quote'] in rest and not e.get('use'):
                flags.append('redundant support '+e['id'])
    flag(c['confidence']=='high' and any(e['mode']=='ocr' for e in support),'high confidence from OCR')
    flag(c['relation']=='measures' and not c.get('metric'),'name the metric')
    flag(bool(c.get('metric')) and len(numbers(primary))>1 and c.get('value') is not None,'verify group/value binding')
    obj={k:v for k,v in c.items() if k not in ('refs','uri','graphs','sources','evidence','case_id')}
    obj.update(basis=basis,modality=mod,polarity=pol,case_id=case_id,evidence=spans,
               sources=[docs[d] for d in sorted({e['doc'] for e in spans})])
    return obj,flags

def evaluate(s,rows):
    errors=[]; pending=[]; warnings=[]; records=[]; gaps=[]; checks={}; blocked=[]
    blocks={r['id']:r for r in rows}
    if fingerprint(rows)!=s['index_hash']:errors.append('block index changed, rescan')
    for name,sha in list(s['inputs'].items())+[(d['file'],d.get('sha256')) for d in s['docs']]:
        if not (inp/name).is_file() or digest(inp/name)!=sha:errors.append('source changed or missing '+name)
    stale=bool(errors)
    docs=documents(s,blocks,errors,warnings)
    if not rows:errors.append('No readable material')
    if not s['claims']:errors.append('No claim or documented gap')
    seen={}; comparable=defaultdict(list)
    for key,c in s['claims'].items():
        try:
            if c.get('basis') in ('not_reported','unsupported','unreadable','out_of_scope'):
                need(c.get('why') and c.get('scope') and c.get('statement'),'record missing item, search scope and reason')
                gaps.append(c)
                continue
            rec,flags=check_one(c,blocks,docs,s['case_id'])
            for other in rec.get('links',[]):
                need(other in s['claims'] and other!=key,'broken claim link '+str(other))
            sig=[clean(rec.get(k,'')) for k in ('subject','metric','scope','comparator')]
            exact=tuple(sig+[clean(rec.get(k,'')) for k in ('relation','object','polarity','modality','value','unit','qualifiers')])
            need(exact not in seen,'duplicate of '+str(seen.get(exact))+' merge sources or refine scope')
            seen[exact]=key
            if rec.get('metric'):
                comparison=rec['relation'] in ('higher_than','lower_than','differs_from')
                family=('comparison',clean(rec['object'])) if comparison else (rec['relation'],'')
                comparable[tuple(sig)+family].append(rec)
            checks[key]=flags
            if flags and (not isinstance(rec.get('review'),str) or len(rec['review'].strip())<5):pending.append(key+' '+', '.join(flags))
            records.append(rec)
        except (ValueError,TypeError,KeyError,AttributeError) as err:
            errors.append(key+' '+str(err));blocked.append(key)
    for group in comparable.values():
        if len({(c['relation'],c['object'],c['polarity'],str(c.get('value'))) for c in group})>1:
            ids=[c['id'] for c in group]
            warnings.append('check same metric and scope '+str(ids))
            for c in group:
                if not c.get('review'):pending.append(c['id']+' reconcile competing values')
    if stale or any(' metadata ' in err for err in errors):records=[]
    waiting={v.split(' ',1)[0] for v in pending}
    ready=[attach(r) for r in records if r['id'] not in waiting]
    available={r['id'] for r in ready+gaps}
    for q,ids in s['coverage'].items():
        if not isinstance(ids,list):continue  # legacy free-text scope notes
        if not ids:errors.append('empty coverage '+q)
        for cid in ids:
            if not isinstance(cid,str) or cid not in available:
                errors.append('coverage '+q+' references unpublished ID '+str(cid))
    for r in ready:
        for cid in r.get('links',[]):
            if cid not in available:errors.append(r['id']+' links to unpublished ID '+cid)
    audit=dict(errors=errors,pending=pending,warnings=warnings,checks=checks,blocked=blocked,
               submitted_ids=list(s['claims']),exported=[r['id'] for r in ready],gaps=[c['id'] for c in gaps],
               coverage=s['coverage'],documents=s['docs'])
    return ready,gaps,list(docs.values()),audit

def build(s,rows,write):
    ready,gaps,docs,audit=evaluate(s,rows)
    errors=audit['errors']; pending=audit['pending']
    pages=serialize(ready)
    evidence=[dict(claim_id=r['id'],**e) for r in ready for e in r['evidence']]
    limits=s['limits']+[g['id']+' '+str(g['why']) for g in gaps]+[r['id']+' '+str(r['uncertainty']) for r in ready if r.get('uncertainty')]+pending+errors
    main=dict(claims=ready,gaps=gaps,coverage=s['coverage'])
    library=dict(claims=ready,assertions=ready,nanopublications=ready,nanopubs=ready,main_result=main,result=main,
                 evidence=evidence,sources=docs,provenance=docs,uncertainty=limits,changes=s['changes'],gaps=gaps,
                 coverage=s['coverage'],trig=pages['nanopubs.trig'])
    for r in ready+gaps:
        library.setdefault(r['id'],r)
        library['id:'+r['id']]=r
    def unresolved(x):
        if isinstance(x,str) and x.startswith('@id:') and x[1:] not in library:
            errors.append('unresolved record '+x)
        elif isinstance(x,dict):
            for v in x.values():unresolved(v)
        elif isinstance(x,list):
            for v in x:unresolved(v)
    unresolved(s['fields'])
    fields=spec(s['contract'])
    fields.update({k:library[k] for k in fields if k in library})
    fields.update(expand(s['fields'],library))
    data=dict(main_result=main,evidence=evidence,sources=docs,uncertainty=limits,changes=s['changes'],
              artifacts=list(pages)+['audit.json','review.md','evidence.tsv'])
    data.update(fields)
    data['case_id']=s['case_id']
    status=s['status']
    if not ready and status=='success' and not gaps:errors.append('no exportable records')
    if s['case_id'] is None:errors.append('case_id unavailable')
    data['status']=s['fields'].get('status',status)
    data['reason']=s['fields'].get('reason',s['reason'])
    schema=s['contract']
    if isinstance(schema,dict) and 'properties' in schema and schema.get('additionalProperties') is False:
        data={k:v for k,v in data.items() if k in schema['properties'] or k=='case_id'}
    if not write:
        data=load(out/'result.json',{})
        if data!=load(work/'snapshot.json'):audit['warnings'].append('manual result edits, verify custom fields')
        if data.get('case_id')!=s['case_id']:errors.append('case_id changed')
    for k in spec(schema):
        if k not in data or data[k] is None:errors.append('unfilled contract key '+k)
    if isinstance(schema,dict) and 'properties' in schema:errors.extend(schema_issues(data,schema))
    if (errors or pending) and status=='success':status='partial'
    if status!='success' and (status!=s['status'] or data.get('status') in ('success','成功')):
        if 'status' in data:data['status']=status
        if 'reason' in data:data['reason']=' | '.join((errors+pending)[:4]) or s['reason']
    md=[f"# {s['case_id']} · {status}",str(s['reason'] or '')]
    stream=io.StringIO()
    w=csv.writer(stream,delimiter='\t',lineterminator='\n')
    w.writerow('claim evidence role file page section location locator start end quote'.split())
    for r in ready:
        md+=[f"## {r['id']} · {r['statement']}",r['uri'],f"{r['subject']} → {r['relation']} → {r['object']}",
             f"{r['scope']} · {r['basis']} · {r['polarity']} · {r['modality']}",r['confidence']+' · '+r['why']]
        if r.get('review'):md.append(str(r['review']))
        for e in r['evidence']:
            f=next(d['file'] for d in docs if d['id']==e['doc'])
            loc=f+(' p.'+str(e['page']) if e.get('page') else '')+' · '+e['section']+' · '+e['location']+' '+e['locator']
            md.append(f"> {e['quote']}\n\n{e['role']} · {e['id']} · {loc} · {e['use']}")
            cells=[r['id'],e['id'],e['role'],f,e.get('page',''),e['section'],e['location'],e['locator'],e['start'],e['end'],e['quote']]
            w.writerow(["'"+x if isinstance(x,str) and x.lstrip().startswith(('=','@','-','+')) else x for x in cells])
    md+=['## Sources']+[f"{d['id']} · {d['file']} · {d['title']} · {', '.join(map(str,d['authors']))} · {d['year']} · {d['version']} · {d['identifier'] or d.get('sha256','')}" for d in docs]
    md+=['## Limits and unresolved items']+list(dict.fromkeys(limits+errors))
    pages.update({'review.md':'\n\n'.join(md)+'\n','evidence.tsv':stream.getvalue()})
    audit.update(status=status,result_keys=list(data),hashes={k:rawhash(v) for k,v in pages.items()})
    if write:
        for name,text in pages.items():save(out/name,text)
        save(out/'audit.json',audit)
        save(out/'result.json',data)
        save(work/'snapshot.json',data)
    else:
        for name,text in pages.items():
            p=out/name
            if not p.is_file() or p.read_text(encoding='utf-8')!=text:errors.append('artifact mismatch '+name)
        if not (out/'audit.json').exists():errors.append('missing audit')
    print('status',status,'exported',len(ready),'spans',len(evidence),'gaps',len(gaps),'errors',len(errors),'pending',len(pending))
    print('\n'.join((errors+pending+audit['warnings'])[:18]))
    return audit

def main():
    global inp,out,work,state
    cli=argparse.ArgumentParser()
    cli.add_argument('--base',type=Path)
    cmds=cli.add_subparsers(dest='cmd',required=True)
    p=cmds.add_parser('scan')
    p.add_argument('--files',nargs='+')
    p.add_argument('--inline',nargs='+',default=[])
    p.add_argument('--reset',action='store_true')
    p.add_argument('--ocr',type=int,default=3)
    p=cmds.add_parser('find')
    p.add_argument('query',nargs='?',default='')
    p.add_argument('--doc');p.add_argument('--section')
    p.add_argument('--ids',nargs='+')
    p.add_argument('--page',nargs='+',type=int)
    p.add_argument('--results',action='store_true')
    for k,n in [('limit',18),('start',0),('around',0)]:p.add_argument('--'+k,type=int,default=n)
    p=cmds.add_parser('page')
    p.add_argument('doc');p.add_argument('page',type=int);p.add_argument('--layout',action='store_true')
    cmds.add_parser('put').add_argument('file',nargs='?',default='-')
    cmds.add_parser('check')
    cmds.add_parser('vocab')
    args=cli.parse_args()
    if args.cmd=='vocab':print(dump(RELATIONS));return
    inp,work,out=[args.base/k if args.base else Path('/input' if k=='input' else '/app/'+k) for k in ('input','work','output')]
    for p in work,out:p.mkdir(parents=True,exist_ok=True)
    state=work/'state.json'
    if args.cmd=='scan':
        try:return scan(args)
        except (OSError,TypeError,ValueError,AttributeError,RuntimeError) as exc:
            if not state.exists():
                try:case=load(inp/'case.json',{})
                except (OSError,ValueError):case={}
                if not isinstance(case,dict):case={}
                save(out/'result.json',{**spec(case.get('output_contract',{})),
                    'case_id':case.get('case_id',case.get('id')),'status':'unable',
                    'reason':str(exc),'uncertainty':['Scan failed. Check source paths, encoding and requested fields.']})
            raise
    s=load(state);need(s,'run scan first')
    rows=load(work/'blocks.json')
    if args.cmd in ('page','find'):return find(args,s,rows)
    if args.cmd=='put':
        raw=Path(args.file).read_bytes() if args.file!='-' else sys.stdin.buffer.read()
        b=json.loads(raw.decode('utf-8-sig'),object_pairs_hook=unique)
        amend(s,b)
        build(s,rows,True)
        save(state,s)
        save(work/f"revision-{len(s['changes']):03}.json",b)
    else:
        audit=build(s,rows,False)
        if audit['errors'] or audit['pending']:sys.exit(1)

if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf8')
    try:main()
    except (OSError,ValueError,TypeError,KeyError,AttributeError,StopIteration,re.error,RuntimeError,IndexError,ImportError) as e:sys.exit(f'{type(e).__name__}: {e}')
