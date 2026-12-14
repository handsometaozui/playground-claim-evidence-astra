"""Local contract helpers adapted from Paper Trail."""
import os,json,re

def dump(x):
    return json.dumps(x,ensure_ascii=False,indent=2)
def load(p,default=None):
    return json.loads(p.read_text(encoding='utf-8-sig')) if p.exists() else default
def save(p,x):
    tmp=p.with_suffix(p.suffix+'.tmp')
    tmp.write_text(x if isinstance(x,str) else dump(x)+'\n',encoding='utf8')
    os.replace(tmp,p)
def spec(obj):
    if isinstance(obj,str):
        return {obj:None} if re.fullmatch(r'[\w.-]+',obj) else {}
    if isinstance(obj,list):
        fields={}
        for x in obj:
            if isinstance(x,str):
                fields[x]=None
            elif isinstance(x,dict):
                name=x.get('name') or x.get('key') or x.get('field') or x.get('field_name')
                fields.update({name:None} if isinstance(name,str) else spec(x))
        return fields
    if not isinstance(obj,dict):
        return {}
    if isinstance(obj.get('properties'),dict):
        return {k:None for k in obj['properties']} | spec(obj.get('required',[]))
    result={}
    for k,v in obj.items():
        if k in ('fields','required_fields','optional_fields','required','schema','result.json','result_schema','json_schema','output_fields') and isinstance(v,(list,dict)):
            result.update(spec(v))
        elif k not in ('type','$schema','additionalProperties','description','instructions') or not any(key in obj for key in ['properties','fields','required_fields']):
            result[k]=None
    return result

def schema_issues(obj, schema, path='$'):
    if not isinstance(schema,dict):return []
    issues=[]
    checks={'object':dict,'array':list,'string':str,'number':(int,float),'integer':int,'boolean':bool,'null':type(None)}
    t=schema.get('type')
    if isinstance(t,str) and t in checks and (not isinstance(obj,checks[t]) or t in ('number','integer') and isinstance(obj,bool)):
        return [path+' expected '+t]
    if isinstance(schema.get('enum'),list) and obj not in schema['enum']:issues.append(path+' violates enum')
    if isinstance(obj,dict):
        props=schema.get('properties',{})
        if isinstance(props,dict):
            if isinstance(schema.get('required'),list):
                for k in schema['required']:
                    if isinstance(k,str) and k not in obj:issues.append(path+' missing '+k)
            if schema.get('additionalProperties') is False:
                for k in obj.keys()-props.keys():issues.append(path+' unexpected '+k)
            for k,v in props.items():
                if k in obj:issues+=schema_issues(obj[k],v,path+'.'+k)
    if isinstance(obj,list) and 'items' in schema:
        for i,v in enumerate(obj):
            issues+=schema_issues(v,schema['items'],path+'['+str(i)+']')
    return issues

def expand(x,library):
    if isinstance(x,list):return [expand(v,library) for v in x]
    if isinstance(x,dict):return {k:expand(v,library) for k,v in x.items()}
    if isinstance(x,str) and x.startswith('@') and x[1:] in library:return library[x[1:]]
    return x
