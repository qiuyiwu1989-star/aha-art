import json,base64,re,math
from urllib.parse import parse_qs,urlsplit
ALLOWED={'home','summary','averages','browse','item','test-pool','artists-near','resolve','rule-summary','intent','catalog-facets','curate-match','neighbors','frame-catalog'}
class BadRequest(ValueError):pass
def params(path):
 u=urlsplit(path);p={k:v[-1] for k,v in parse_qs(u.query).items()};p['route']=u.path.rsplit('/',1)[-1]
 if p['route'] not in ALLOWED:raise BadRequest('unknown endpoint')
 if set(p)-{'route','limit','cursor','collection','wv','emo','artist','special','id','file','x','y','keys','q','region','style','rule','min_quality','intent','match','exclude','subject','style_name','review','filter'}:raise BadRequest('unknown parameters')
 if any(len(v)>12000 for v in p.values()):raise BadRequest('parameter too long')
 try:
  if 'limit' in p and not 1<=int(p['limit'])<=60:raise ValueError()
  if 'collection' in p and int(p['collection'])<1:raise ValueError()
  if 'wv' in p and p['wv'] not in ['WV'+str(i) for i in range(1,7)]:raise ValueError()
  if p.get('review') not in (None,'0','1'):raise ValueError()
  if p.get('filter') not in (None,'human'):raise ValueError()
  if p.get('cursor') and p['route']=='frame-catalog':
   token=json.loads(base64.urlsafe_b64decode(p['cursor']))
   if not isinstance(token,dict) or set(token)!={'v','offset','filter'} or not isinstance(token['offset'],int) or token['offset']<0:raise ValueError()
  if p.get('cursor') and p['route']!='frame-catalog':
   token=json.loads(base64.urlsafe_b64decode(p['cursor']))
   if not isinstance(token,dict) or not {'q','id','pos','filter'}<=set(token):raise ValueError()
   if int(token['pos'])<0 or int(token['id'])<1:raise ValueError()
  if 'min_quality' in p and not 0<=float(p['min_quality'])<=1:raise ValueError()
  if p['route']=='neighbors':
   if not p.get('id','').isdigit():raise ValueError()
   excluded=json.loads(p.get('exclude','[]'))
   if not isinstance(excluded,list) or len(excluded)>60 or any(not isinstance(x,int) for x in excluded):raise ValueError()
  if p['route']=='curate-match':
   if 'match' not in p:raise ValueError()
   match=json.loads(p.get('match','{}'))
   if not isinstance(match,dict) or set(match)-{'themes','constraints','east','west','pick'}:raise ValueError()
   arrays=[match.get('themes',[])];pick=match.get('pick',{})
   if not isinstance(pick,dict) or set(pick)-{'styles','subjects','emotions','keywords'}:raise ValueError()
   arrays.extend(pick.values())
   if any(not isinstance(a,list) or len(a)>30 or any(not isinstance(x,str) or len(x)>100 for x in a) for a in arrays):raise ValueError()
   constraints=match.get('constraints',[])
   if not isinstance(constraints,list) or len(constraints)>20:raise ValueError()
   for constraint in constraints:
    if not isinstance(constraint,dict) or set(constraint)-{'vlt','vgt','aLt','agt','region'}:raise ValueError()
    for key,val in constraint.items():
     if key=='region':
      if val not in ('east','west'):raise ValueError()
     elif not 0<=float(val)<=1:raise ValueError()
  if p['route']=='intent':
   if 'intent' not in p:raise ValueError()
   intent=json.loads(p.get('intent','{}'))
   if not isinstance(intent,dict) or set(intent)-{'wv','emo','tv','ta','hit'}:raise ValueError()
   for k in ('wv','emo'):
    if not isinstance(intent.get(k,[]),list) or len(intent.get(k,[]))>30 or any(not isinstance(x,str) or len(x)>100 for x in intent.get(k,[])):raise ValueError()
   for k in ('tv','ta'):
    if intent.get(k) is not None and not 0<=float(intent[k])<=1:raise ValueError()
  if 'rule' in p or p['route']=='rule-summary':
   rule=json.loads(p.get('rule','{}'))
   if not isinstance(rule,dict) or set(rule)-{'emo','wv','region','limit'}:raise ValueError()
   for k in ('emo','wv'):
    if k in rule and (not isinstance(rule[k],list) or len(rule[k])>30 or any(not isinstance(x,str) or len(x)>100 for x in rule[k])):raise ValueError()
   if rule.get('limit') is not None and (not isinstance(rule['limit'],int) or not 1<=rule['limit']<=100000):raise ValueError()
   if rule.get('region') and rule['region'] not in ('east','west'):raise ValueError()
  if 'q' in p and len(p['q'])>200:raise ValueError()
  if 'style' in p and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',p['style']):raise ValueError()
  if p['route']=='resolve':
   keys=json.loads(p.get('keys','[]'))
   if not isinstance(keys,list) or not 1<=len(keys)<=60 or any(not isinstance(k,(str,int)) or isinstance(k,bool) or len(str(k))>1024 for k in keys):raise ValueError()
  if p['route']=='item' and not (p.get('id') or p.get('file')):raise ValueError()
 except Exception as e:raise BadRequest('invalid parameters') from e
 if len(path)>16000:raise BadRequest('query too long')
 if 'region' in p and p['region'] not in ('east','west'):raise BadRequest('invalid region')
 if p.get('cursor') and p['route']!='frame-catalog':
  try:
   if token['q'] is not None and not math.isfinite(float(token['q'])):raise ValueError()
  except Exception as e:raise BadRequest('invalid cursor quality') from e
 if p['route']=='artists-near':
  try:
   if not all(math.isfinite(float(p.get(k,0))) and 0<=float(p.get(k,0))<=1 for k in ('x','y')):raise ValueError()
  except Exception as e:raise BadRequest('invalid coordinates') from e
 return p
