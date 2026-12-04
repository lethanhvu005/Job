"""Daily Canada job search, strict evidence-first filtering, optional CSV imports.

Requires SERPAPI_KEY for live collection. Never applies to jobs or bypasses logins/CAPTCHAs.
"""
from __future__ import annotations
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

BASE = Path(__file__).resolve().parent
CONFIG = json.loads((BASE / 'config.json').read_text(encoding='utf-8'))
FIELDS = ['source','company','title','location','salary','posted','apply_method','apply_url','job_url','salary_min_cad_annual','salary_min_cad_hourly','age_hours','status','reason','search_query','collected_at']


def norm(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip()


def salary_minimum(text):
    """Returns (annual, hourly, decision) from explicit CAD salary text.
    Reject ambiguous currencies and unlabelled salary frequency; ranges use LOW end.
    """
    s = norm(text).lower().replace(',', '')
    if not s or s in ('n/a', 'none', 'not disclosed', 'salary not provided'):
        return None, None, 'salary_missing'
    if re.search(r'\b(usd|us\$|eur|gbp|€|£)\b', s):
        return None, None, 'foreign_currency'
    # Preserve currency uncertainty. Canada-specific feed often has '$' only, but do not assume
    # values are CAD if source is unrecognized outside Canadian listings (location validated separately).
    m = re.search(r'(?:ca\$|cad\s*\$?|\$)?\s*(\d+(?:\.\d+)?)\s*(k|m)?(?:\s*[-–—]\s*(?:ca\$|cad\s*\$?|\$)?\s*\d+(?:\.\d+)?\s*[km]?)?', s)
    if not m: return None, None, 'salary_unparseable'
    val = float(m.group(1)) * ({'k':1000,'m':1000000}.get(m.group(2), 1))
    if val < 1: return None, None, 'salary_unparseable'
    annual = hourly = None
    if re.search(r'(/\s*(?:year|yr|annum)|per\s+(?:year|annum)|annually|annual|a year|yearly)',s):
        annual = val
    elif re.search(r'(/\s*(?:hour|hr|h)\b|per\s+hour|hourly|an hour)',s):
        hourly = val
    elif re.search(r'(/\s*month\b|per\s+month|monthly)',s):
        annual = val*12
    elif re.search(r'(/\s*week\b|per\s+week|weekly)',s):
        annual = val*52
    else:
        return None, None, 'salary_period_unknown'
    return annual, hourly, 'salary_ok'


def posting_age_hours(posted, now=None):
    now = now or datetime.now(timezone.utc)
    s = norm(posted).lower()
    if not s: return None
    if 'just posted' in s or 'today' in s or 'now' == s: return 0
    if 'yesterday' in s: return 24
    if '30+' in s: return 24*30
    m = re.search(r'(\d+)\s*\+?\s*(minute|min|hour|hr|day|week|month)s?\s+ago',s)
    if m:
        v=int(m.group(1)); unit=m.group(2)
        if unit.startswith(('minute','min')): return v/60
        if unit.startswith(('hour','hr')): return float(v)
        if unit.startswith('day'): return float(v*24)
        if unit.startswith('week'): return float(v*168)
        if unit.startswith('month'): return float(v*720)
    try:
        d=datetime.fromisoformat(s.replace('z','+00:00'))
        if d.tzinfo is None: return None  # date-only unknown clock -> review
        return max(0,(now-d.astimezone(timezone.utc)).total_seconds()/3600)
    except ValueError:
        return None


def allowed_location(location):
    s=norm(location).lower()
    s=re.sub(r'\s+', ' ',s)
    if not s: return None
    # Only explicit municipalities; "Greater Vancouver" could include unwanted places.
    if re.search(r'\b(?:west vancouver|north vancouver|burnaby|vancouver)\b',s):
        if re.search(r'\b(?:wa|washington|usa|united states)\b',s): return False
        return True
    if re.search(r'\b(?:british columbia|bc|canada|remote|greater vancouver|metro vancouver)\b',s): return None
    return False


def title_matches(title):
    t=norm(title).lower()
    if not t: return False
    return any(re.search(r'(?<!\w)'+re.escape(k.lower())+r'(?!\w)',t) for k in CONFIG['title_keywords'])


def identify_source(via, *urls):
    txt=' '.join(norm(x).lower() for x in (via,)+urls)
    if 'glassdoor' in txt: return 'Glassdoor'
    if 'indeed' in txt: return 'Indeed'
    return 'Unknown'


def classify_apply(options, hint=''):
    """Classifies only evidenced apply method; does not click or auto-submit."""
    for opt in options or []:
        name=norm(opt.get('title') or opt.get('name')).lower()
        url=norm(opt.get('link') or opt.get('url'))
        if not url.startswith(('https://','http://')): continue
        if re.search(r'company site|employer site|company website|external site|on company',name):
            return 'Apply on Company Site',url
        if 'indeed' in name or 'glassdoor' in name or 'easy apply' in name or 'apply now' in name:
            return 'Apply Now / Easy Apply',url
    s=norm(hint).lower()
    if re.search(r'company site|employer site',s): return 'Apply on Company Site',''
    if re.search(r'apply now|easy apply',s): return 'Apply Now / Easy Apply',''
    return 'Unknown',''


def candidate_from_job(job, query, now):
    options=job.get('apply_options') or []
    ext=job.get('detected_extensions') or {}
    posting=ext.get('posted_at') or job.get('posted_at') or job.get('date') or ''
    pay=ext.get('salary') or job.get('salary') or ''
    link=job.get('share_link') or job.get('job_url') or job.get('link') or ''
    via=job.get('via') or job.get('source') or ''
    method,apply_url=classify_apply(options,job.get('apply_method',''))
    source=identify_source(via,link,*[o.get('link','') for o in options])
    if not link: link=apply_url
    return {'source':source,'company':job.get('company_name') or job.get('company') or '',
        'title':job.get('title') or job.get('job_title') or '', 'location':job.get('location') or '',
        'salary':pay,'posted':posting,'apply_method':method,'apply_url':apply_url,'job_url':link,
        'search_query':query,'collected_at':now.isoformat()}


def evaluate(row,now):
    row={k:norm(row.get(k,'')) for k in FIELDS}
    review=[]; reject=[]
    if not title_matches(row['title']): reject.append('keyword_not_matching_title')
    loc=allowed_location(row['location'])
    if loc is False: reject.append('outside_allowed_cities')
    elif loc is None: review.append('location_ambiguous')
    annual,hourly,paystatus=salary_minimum(row['salary'])
    row['salary_min_cad_annual']='' if annual is None else f'{annual:.0f}'
    row['salary_min_cad_hourly']='' if hourly is None else f'{hourly:.2f}'
    if paystatus != 'salary_ok': review.append(paystatus)
    elif annual is not None and annual < CONFIG['min_annual_cad']: reject.append('annual_salary_below_minimum')
    elif hourly is not None and hourly < CONFIG['min_hourly_cad']: reject.append('hourly_salary_below_minimum')
    age=posting_age_hours(row['posted'],now)
    row['age_hours']='' if age is None else f'{age:.2f}'
    if age is None: review.append('post_date_unknown')
    elif age > CONFIG['lookback_hours']: reject.append('older_than_72_hours')
    if CONFIG.get('require_source') and row['source'] not in ('Indeed','Glassdoor'):
        review.append('source_not_proven')
    if row['apply_method']=='Unknown': review.append('apply_method_unknown')
    if not row['apply_url']: review.append('apply_url_missing')
    if reject: row['status']='REJECTED';row['reason']=';'.join(reject+review)
    elif review: row['status']='REVIEW';row['reason']=';'.join(review)
    else: row['status']='ACCEPTED';row['reason']=''
    return row


def import_csv(path,now):
    found=[]
    with open(path,'r',encoding='utf-8-sig',newline='') as f:
        rd=csv.DictReader(f)
        for raw in rd:
            d={re.sub(r'\W+','',k or '').lower():v for k,v in raw.items()}
            def grab(*names):
                for x in names:
                    key=re.sub(r'\W+','',x).lower()
                    if d.get(key):return d[key]
                return ''
            source=identify_source(grab('source'),str(path))
            method,url=classify_apply([{'name':grab('apply method','application method'),'link':grab('apply url','application url')}],grab('apply method','application method'))
            if not url: url=grab('apply url','application url')
            found.append({'source':source,'company':grab('companyname','company','company name'),
                'title':grab('job title','jobtitle','title'), 'location':grab('location'),
                'salary':grab('salary'), 'posted':grab('date posted','posted','post date','posted at'),
                'apply_method':method,'apply_url':url, 'job_url':grab('link','url','job url'),
                'search_query':'import:'+Path(path).name,'collected_at':now.isoformat()})
    return found


def fetch_live(now,max_requests):
    key=os.getenv('SERPAPI_KEY','').strip()
    if not key:
        raise SystemExit('SERPAPI_KEY is missing. Add GitHub Actions secret or run with --no-live to process CSV only.')
    allrows=[]; count=0
    for group in CONFIG['keyword_groups']:
        for location in CONFIG['locations']:
            if count>=max_requests: return allrows
            q=f'{group} jobs posted last 3 days'
            print(f'API {count+1}/{max_requests}: {q} | {location}',flush=True)
            try:
                r=requests.get('https://serpapi.com/search.json',params={'engine':'google_jobs','q':q,'location':location,'hl':'en','gl':'ca','api_key':key,'no_cache':'true'},timeout=40)
                r.raise_for_status();obj=r.json()
                if obj.get('error'):
                    print('API error:',obj['error'],file=sys.stderr); continue
                for job in obj.get('jobs_results',[]):
                    allrows.append(candidate_from_job(job,q+' | '+location,now))
            except (requests.RequestException,ValueError) as e:
                print(f'API failure: {e}',file=sys.stderr)
            count+=1
            time.sleep(0.3)
    return allrows


def deduplicate(rows):
    seen=set();result=[]
    for r in rows:
        link=norm(r.get('job_url') or r.get('apply_url'))
        # dedup by stable company,title,location; source variants are folded together
        key=(norm(r.get('company')).lower(),norm(r.get('title')).lower(),norm(r.get('location')).lower())
        if not any(key) and not link:continue
        if key in seen:continue
        seen.add(key);result.append(r)
    return result


def export(rows,out_dir,now):
    out_dir.mkdir(parents=True,exist_ok=True)
    for label in ['ACCEPTED','REVIEW','REJECTED']:
        path=out_dir/(label.lower()+'.csv')
        with path.open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=FIELDS,extrasaction='ignore');w.writeheader();w.writerows([r for r in rows if r['status']==label])
    with (out_dir/'all_results.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=FIELDS,extrasaction='ignore');w.writeheader();w.writerows(rows)
    report={'generated_at':now.isoformat(),'total':len(rows),**{x.lower():sum(r['status']==x for r in rows) for x in ['ACCEPTED','REVIEW','REJECTED']}}
    (out_dir/'summary.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--csv',action='append',default=[],help='CSV exported from Indeed/Glassdoor extensions; repeatable')
    parser.add_argument('--no-live',action='store_true',help='Do not call SerpAPI')
    parser.add_argument('--max-requests',type=int,default=CONFIG['max_requests'])
    parser.add_argument('--out',default='output')
    args=parser.parse_args()
    now=datetime.now(timezone.utc)
    rows=[]
    if not args.no_live:rows.extend(fetch_live(now,args.max_requests))
    for path in args.csv: rows.extend(import_csv(path,now))
    rows=deduplicate(rows)
    export([evaluate(r,now) for r in rows],BASE/args.out,now)

if __name__=='__main__': main()
