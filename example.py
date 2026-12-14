"""20 synthetic claims, paired fault probes and ordinary CLI replay. Local demo only."""
import copy,json,os,sys,subprocess,re
from pathlib import Path

# id, subject, predicate, object, scope, short source, extra annotations
CASES=[
 ('C01','Tile A','measures','18 °C','noon','At noon Tile A reached 18 °C.',{'metric':'temperature','value':'18','unit':'°C'}),
 ('C02','Tile B','measures','22 °C','noon','At noon Tile B reached 22 °C.',{'metric':'temperature','value':'22','unit':'°C'}),
 ('C03','Tile A','lower_than','Tile B','noon','Tile A was cooler than Tile B at noon.',{'metric':'temperature'}),
 ('C04','Reflectance','associated_with','cooling','outdoors','Outdoors, reflectance was associated with cooling.',{}),
 ('C05','Sensor','uses','infrared optics','trial','The trial sensor uses infrared optics.',{}),
 ('C06','Sensor','limited_by','fog','field','In the field, fog limited the sensor.',{}),
 ('C07','Calibration','requires','a reference panel','lab','In the lab, calibration requires a reference panel.',{}),
 ('C08','Shade','decreases','heat flux','summer','Shade may decrease heat flux in summer.',{'modality':'possible','confidence':'medium'}),
 ('C09','Wind','increases','loss','night','Wind did not increase loss at night.',{'polarity':'negative'}),
 ('C10','Coating','differs_from','control','winter','In winter the coating showed no significant difference from control in reflectance.',{'metric':'reflectance','polarity':'no_significant_difference'}),
 ('C11','Model X','evaluated_on','roof set','pilot','The pilot evaluated Model X on the roof set.',{}),
 ('C12','Model X','predicts','temperature','daytime','Model X predicts daytime temperature.',{}),
 ('C13','Emissivity','defined_as','ratio to blackbody emission','glossary','The glossary defines emissivity as the ratio to blackbody emission.',{'modality':'definition'}),
 ('C14','Panel','has_property','rough surface','after exposure','After exposure the panel had a rough surface.',{}),
 ('C15','Heater','increases','flux','bench','On the bench the heater increased flux.',{}),
 ('C16','偏差','measures','2 mm','室温','室温下，偏差为 2 mm。',{'metric':'长度偏差','value':'2','unit':'mm'}),
 ('C17','光照','associated_with','漂移','露天','露天观测提示光照与漂移可能相关。',{'modality':'possible','confidence':'medium'}),
 ('C18','仪器甲','uses','双通道','室内','室内测试中仪器甲采用双通道。',{}),
 ('C19','记录器','measures','5 Hz','试验','试验正文记载记录器采样率为 5 Hz。',{'metric':'采样率','value':'5','unit':'Hz','basis':'conflict','uncertainty':'附表另报 4 Hz，缺少裁决依据。','confidence':'medium'}),
 ('C20','Tile B','higher_than','Tile A','noon','At noon Tile B was 4 °C warmer than Tile A.',{'metric':'temperature','value':'4','unit':'°C','basis':'inferred','derivation':'22 °C minus 18 °C equals 4 °C.','modality':'author_interpretation','confidence':'medium'})]

def run(root,*args,data=None,code=0):
    p=subprocess.run([sys.executable,str(Path(__file__).resolve().with_name('nano.py')),'--base',str(root),*args],
                     input=json.dumps(data,ensure_ascii=False) if data is not None else None,capture_output=True,
                     text=True,encoding='utf8',env=dict(os.environ,PYTHONUTF8='1'))
    assert p.returncode==code,(p.stdout,p.stderr)
    return p.stdout

def read(path):return json.loads(path.read_text(encoding='utf-8'))

def demo(root):
    root.mkdir(parents=True,exist_ok=False)
    inp=root/'input';inp.mkdir()
    lines=['Synthetic roof study | Example Authors | 2025 | rev-A | demo:roof']
    claims=[]
    for k,sub,rel,obj,scope,sentence,extra in CASES:
        if k!='C20':lines.append(sentence)
        refs=['D1.'+str(len(lines))]
        note='Single observation, same entity and scope as quoted.'
        if k=='C10':note='No significant difference does not establish equivalence.'
        if k in ('C08','C17'):note='Tentative wording is preserved, not treated as a demonstrated effect.'
        if k=='C09':note='Negation applies to an increase in loss, not to the presence of wind.'
        if k=='C19':
            refs=[dict(block='D1.20',use='正文报告'),dict(block='D1.21',role='counter',use='附表反证')]
            note='两处口径相同，主张仅限于正文报告。'
        if k=='C20':
            refs=[dict(block='D1.2',use='subtrahend'),dict(block='D1.3',use='minuend')]
            note='Difference computed from matched noon observations; no extrapolation.'
        c=dict(id=k,subject=sub,relation=rel,object=obj,statement=sentence,scope=scope,refs=refs,confidence='high',why=note)
        c.update(extra)
        if k=='C20':c.update(review='Tile B minus Tile A at noon, degrees Celsius.',modality='calculated')
        claims.append(c)
    lines.append('试验附表记载记录器采样率为 4 Hz。')
    (inp/'paper.txt').write_text('\n'.join(lines),encoding='utf8')
    schema={'required_fields':['case_id','status','answers','sources','evidence','uncertainty','changes']}
    (inp/'case.json').write_text(json.dumps(dict(case_id='synthetic-only',output_contract=schema)),encoding='utf8')
    meta={'D1':dict(title='Synthetic roof study',authors=['Example Authors'],year=2025,version='rev-A',
                    identifier='demo:roof',dataset='synthetic',refs=['D1.1'])}
    run(root,'scan')
    assert read(root/'output/result.json')['status']=='partial'
    draft=dict(claims=claims,metadata=meta,fields={'answers':'@claims'},coverage={'paper.txt':'C01–C20 synthetic probes'},
               status='success',change='Synthetic scope, one property or comparison per id')
    run(root,'put',data=draft)
    print(run(root,'check'))
    audit=read(root/'output/audit.json')
    assert len(audit['exported'])==20 and not audit['pending'] and not audit['errors'],audit
    assert len(read(root/'output/result.json')['answers'])==20
    # Compare exact whole-block quote existence alone with the complete workflow.
    mutations={
      'C01':dict(refs=['D1.2::18.8 °C']),
      'C02':dict(object='23 °C',value='23',statement='Tile B reached 23 °C.'),
      'C03':dict(subject='Tile Z',statement='Tile Z was cooler than Tile B at noon.'),
      'C04':dict(relation='causes',statement='Reflectance caused cooling outdoors.'),
      'C05':dict(statement='The trial sensor uses infrared optics and improves reliability.'),
      'C06':dict(refs=['D1.999']),
      'C07':dict(relation='unknown'),
      'C08':dict(modality='observed',statement='Shade decreases heat flux in summer.'),
      'C09':dict(polarity='positive',statement='Wind increased loss at night.'),
      'C10':dict(polarity='negative',statement='The coating and control are equivalent.'),
      'C16':dict(unit='cm',statement='室温下，偏差为 2 cm。',object='2 cm'),
      'C19':dict(refs=['D1.20']),
      'C20':dict(derivation=''),
    }
    original=(root/'output/nanopubs.jsonl').read_bytes()
    bad=copy.deepcopy(claims)
    for c in bad:
        if c['id'] in mutations:c.update(mutations[c['id']])
    def exists(ref):
        if isinstance(ref,dict):ref=ref['block']
        key,sep,text=ref.partition('::')
        n=int(key.split('.')[1])
        return 1<=n<=len(lines) and (not sep or text in lines[n-1])
    naive=[c['id'] for c in bad if not all(map(exists,c['refs']))]
    run(root,'put',data=dict(claims=bad,status='success',change='Controlled fault injection'))
    a=read(root/'output/audit.json')
    detected=set(a['blocked'])|{msg.split()[0] for msg in a['pending']}
    print('quote existence only',naive,'blocked',a['blocked'],'pending',a['pending'])
    assert set(mutations)==detected and a['status']=='partial',a
    run(root,'check',code=1)
    run(root,'put',data=dict(claims=claims,status='success',change='Restore reviewed propositions'))
    run(root,'check')
    assert original==(root/'output/nanopubs.jsonl').read_bytes()
    print('PASS nanopublications: 20 examples, 13 targeted mutations, byte-stable JSONL after repair.')
    print('See',root/'output')

if __name__=='__main__':demo(Path(sys.argv[1]))
