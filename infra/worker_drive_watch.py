"""Validation for user-configured watched folders; never opens their contents."""
import json
from pathlib import PurePosixPath


def relative_name(value, empty=False):
    if not isinstance(value,str) or (not value and not empty) or any(ord(c)<32 for c in value):raise ValueError('Invalid output name')
    p=PurePosixPath(value)
    if p.is_absolute() or '..' in p.parts or '\\' in value:raise ValueError('Output names must be relative without .. or backslashes')
    return value


def validate(spec):
    if not isinstance(spec,dict) or set(spec)-{'sources','combine'}:raise ValueError('Watch settings allow sources and combine only')
    sources=spec.get('sources')
    if not isinstance(sources,list) or not sources:raise ValueError('Choose at least one watched directory')
    result=[]
    for item in sources:
        if not isinstance(item,dict) or set(item)-{'directory','include','exclude','prefix','rename'}:raise ValueError('Unknown watched-folder setting')
        directory=item.get('directory')
        if not isinstance(directory,str) or not directory.startswith('/') or '..' in PurePosixPath(directory).parts or any(ord(c)<32 for c in directory):raise ValueError('Watched directory must be an absolute Linux path without ..')
        entry={'directory':str(PurePosixPath(directory))}
        for name,default in [('include',['*.txt']),('exclude',[])]:
            patterns=item.get(name,default)
            if not isinstance(patterns,list) or (name=='include' and not patterns) or any(not isinstance(p,str) or not p or '/' in p or '\\' in p or any(ord(c)<32 for c in p) for p in patterns):raise ValueError('Filename patterns must be a list of basenames, e.g. *.txt')
            entry[name]=patterns
        entry['prefix']=relative_name(item.get('prefix',''),empty=True)
        rename=item.get('rename',{})
        if not isinstance(rename,dict):raise ValueError('rename must map source filenames to output filenames')
        entry['rename']={}
        for name,target in rename.items():
            if not isinstance(name,str) or PurePosixPath(name).name!=name or not name or any(c in name for c in '*?[]'):raise ValueError('rename keys must be exact source filenames')
            target=relative_name(target)
            if PurePosixPath(target).name!=target:raise ValueError('Renamed files must be basenames')
            entry['rename'][name]=target
        result.append(entry)
    combine=spec.get('combine',{'enabled':False})
    if not isinstance(combine,dict) or not isinstance(combine.get('enabled',False),bool):raise ValueError('combine.enabled must be true or false')
    if set(combine)-{'enabled','publisher','folder','include','deduplicate'}:raise ValueError('Unknown combine setting')
    publisher=combine.get('publisher','')
    if not isinstance(publisher,str) or any(not (c.isascii() and (c.isalnum() or c in '_.-')) for c in publisher):raise ValueError('Invalid combine publisher worker name')
    folder=relative_name(combine.get('folder','Combined'))
    include=combine.get('include',['*.txt'])
    if not isinstance(include,list) or not include or any(not isinstance(p,str) or not p or '/' in p or '\\' in p for p in include):raise ValueError('Combine include must contain basename patterns')
    deduplicate=combine.get('deduplicate',False)
    if not isinstance(deduplicate,bool):raise ValueError('combine.deduplicate must be true or false')
    combine={'enabled':combine.get('enabled',False),'publisher':publisher,'folder':folder,'include':include,'deduplicate':deduplicate}
    return {'sources':result,'combine':combine}


def load(path):
    with open(path) as stream:return validate(json.load(stream))
