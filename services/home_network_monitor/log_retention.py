"""Bound report lifetime and storage; only operates on this monitor's reports."""
import os
import re


def cleanup(directory, now, days=30, total_bytes=120*1024*1024, daily_bytes=10*1024*1024):
    owned=[p for p in directory.glob('*.jsonl') if re.fullmatch(r'\d{4}-\d{2}-\d{2}\.jsonl',p.name)]
    removed=trimmed=0
    for p in owned:
        if p.stat().st_mtime < now-days*86400:
            p.unlink();removed+=1
        elif p.stat().st_size > daily_bytes:
            # Keep full JSON lines in the newest half; never leave partial records.
            with p.open('rb') as f:
                f.seek(max(0,p.stat().st_size-daily_bytes//2));f.readline();tail=f.read()
            tmp=p.with_suffix('.trim');tmp.write_bytes(tail);os.chmod(tmp,0o600);os.replace(tmp,p);trimmed+=1
    owned=sorted([p for p in owned if p.exists()],key=lambda p:p.stat().st_mtime)
    size=sum(p.stat().st_size for p in owned)
    for p in owned:
        if size<=total_bytes:break
        size-=p.stat().st_size;p.unlink();removed+=1
    return {'retention_days':days,'max_reports_bytes':total_bytes,'max_daily_bytes':daily_bytes,
            'remaining_bytes':size,'removed_files':removed,'trimmed_files':trimmed,
            'full_30_day_history_guaranteed':False}
