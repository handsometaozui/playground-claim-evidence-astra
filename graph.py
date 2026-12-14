"""Deterministic local nanopublications. Text and graph exports share one record."""
import json, hashlib, re
from collections import defaultdict

VERSION='1.0.1'
NP='http://www.nanopub.org/nschema#'
PROV='http://www.w3.org/ns/prov#'
RDF='http://www.w3.org/1999/02/22-rdf-syntax-ns#'
DCT='http://purl.org/dc/terms/'
OA='http://www.w3.org/ns/oa#'
XSD='http://www.w3.org/2001/XMLSchema#'
CE='urn:claim-evidence:v1:'
RELATIONS={
 'measures':'reports a measured value for a metric',
 'higher_than':'metric of subject above comparator',
 'lower_than':'metric of subject below comparator',
 'differs_from':'reported difference without direction',
 'associated_with':'association, direction of effect not established',
 'predicts':'predictive relation',
 'increases':'subject raises outcome',
 'decreases':'subject lowers outcome',
 'causes':'explicit causal claim',
 'uses':'method or input used by subject',
 'evaluated_on':'evaluation dataset or setting',
 'has_property':'attribute of subject',
 'supports':'evidence supports proposition',
 'contradicts':'evidence conflicts with proposition',
 'defined_as':'explicit definition',
 'requires':'stated prerequisite',
 'limited_by':'reported limitation',
 'reports':'other relation, supply relation_label'
}

def canonical(obj):
    return json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)

def fingerprint(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()

def node(uri):
    if re.search(r'[\s<>"{}|^\\\x60]',uri):raise ValueError('unsafe IRI')
    return '<'+uri+'>'

def literal(v):
    if isinstance(v,int) and not isinstance(v,bool):return '"'+str(v)+'"^^'+node(XSD+'integer')
    text=v if isinstance(v,str) else canonical(v)
    return json.dumps(text,ensure_ascii=False).replace('\\/','/')

def attach(c):
    """Hash the record before graph naming, including provenance and scope."""
    uri=CE+'np:'+fingerprint([VERSION,c])
    c['uri']=uri
    c['graphs']={key:uri+'#'+key for key in ['head','assertion','provenance','pubinfo']}
    return c

def quads(c):
    uri=c['uri']; graphs=c['graphs']; a=graphs['assertion']; p=graphs['provenance']; info=graphs['pubinfo']
    claim=uri+'#statement'
    triples=[]
    def add(g,s,pred,obj,iri=False):
        if obj is not None and obj!='':
            triples.append((node(s),node(pred),node(obj) if iri else literal(obj),node(g)))
    head=graphs['head']
    add(head,uri,RDF+'type',NP+'Nanopublication',True)
    for rel,g in [('hasAssertion',a),('hasProvenance',p),('hasPublicationInfo',info)]:
        add(head,uri,NP+rel,g,True)
    # Reify the qualified proposition. Never assert an unconditional causal edge.
    add(a,claim,RDF+'type',RDF+'Statement',True)
    sub=c.get('subject_uri') or uri+'#subject'
    add(a,claim,RDF+'subject',sub,True)
    add(a,sub,DCT+'title',c['subject'])
    add(a,claim,RDF+'predicate',CE+'relation:'+c['relation'],True)
    add(a,claim,RDF+'object',c.get('object_uri') or c['object'],bool(c.get('object_uri')))
    if c.get('object_uri'):add(a,c['object_uri'],DCT+'title',c['object'])
    for k in ['statement','scope','polarity','modality','relation_label','metric','value','unit','comparator','qualifiers']:
        add(a,claim,CE+k,c.get(k))
    for k in ['basis','confidence','why','derivation','review','uncertainty','links']:
        add(p,a,CE+k,c.get(k))
    for d in c['sources']:
        doc=uri+'#'+d['id']
        add(p,a,PROV+'wasDerivedFrom',doc,True)
        add(p,doc,PROV+'specializationOf','urn:sha256:'+d['sha256'],True)
        for k in ['file','version','sha256','metadata_evidence','metadata_locator','dataset','missing','field']:
            add(p,doc,CE+k,d.get(k))
        for k,rel in [('title','title'),('year','issued'),('identifier','identifier')]:add(p,doc,DCT+rel,d.get(k))
        for author in d.get('authors',[]):add(p,doc,DCT+'creator',author)
    for i,e in enumerate(c['evidence'],1):
        span=uri+'#span'+str(i)
        add(p,a,PROV+'wasDerivedFrom',span,True)
        add(p,span,RDF+'type',OA+'SpecificResource',True)
        add(p,span,OA+'hasSource',uri+'#'+e['doc'],True)
        # Offsets are relative to an indexed block, not the complete document.
        add(p,span,OA+'hasSelector',span+'-quote',True)
        add(p,span+'-quote',RDF+'type',OA+'TextQuoteSelector',True)
        for k,r in [('exact','quote'),('prefix','prefix'),('suffix','suffix')]:add(p,span+'-quote',OA+k,e[r])
        for k in ('id','block','page','section','location','bbox','start','end','role','locator','mode','block_sha256','use','exclusive_numbers'):
            add(p,span,CE+k,e.get(k))
    add(info,uri,DCT+'identifier',c['id'])
    add(info,uri,PROV+'wasGeneratedBy',uri+'#build',True)
    add(info,uri+'#build',PROV+'used',CE+'software:'+VERSION,True)
    add(info,uri,DCT+'creator',CE+'software:'+VERSION,True)
    add(info,CE+'software:'+VERSION,RDF+'type',PROV+'SoftwareAgent',True)
    add(info,uri,CE+'caseId',c.get('case_id'))
    add(info,uri,CE+'profile','Local, unsigned, generated from reviewed input')
    return sorted(set(triples))

def serialize(claims):
    graphs=defaultdict(list)
    nq=[]
    for c in claims:
        for s,p,o,g in quads(c):
            graphs[g].append(f'  {s} {p} {o} .\n')
            nq.append(f'{s} {p} {o} {g} .\n')
    trig=''.join(g+' {\n'+''.join(rows)+'}\n' for g,rows in sorted(graphs.items()))
    return {'nanopubs.trig':trig,'nanopubs.nq':''.join(nq),
            'nanopubs.jsonl':''.join(canonical(c)+'\n' for c in claims)}
