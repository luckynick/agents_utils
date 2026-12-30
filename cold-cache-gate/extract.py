"""One compact record for each model request in the Claude Code transcripts (numbers only, no text)."""
import json, os, sys
from multiprocessing import Pool

P = os.path.expanduser('~/.claude/projects')
HOME = os.path.expanduser(os.environ.get('COLD_CACHE_GATE_DIR') or '~/.claude/cold-cache-gate')
OUT = os.path.join(HOME, 'requests.jsonl')   # numbers only; rebuilt on every run


def kind(path):
    parts = path[len(P) + 1:].split('/')
    if len(parts) == 2:
        return 'main'
    if 'workflows' in parts:
        return 'wf'
    if 'subagents' in parts:
        return 'sub'
    return 'other'


def one(path):
    seen, order = {}, []
    try:
        with open(path, 'rb') as fh:
            for raw in fh:
                if b'"cache_read_input_tokens"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except Exception:
                    continue
                if d.get('type') != 'assistant':
                    continue
                m = d.get('message') or {}
                u = m.get('usage') or {}
                mid = m.get('id')
                if not mid or m.get('model') == '<synthetic>':
                    continue
                thread = d.get('agentId') or ('side' if d.get('isSidechain') else 'main')
                key = (thread, mid)
                rec = seen.get(key)
                out = u.get('output_tokens') or 0
                if rec is None:
                    cc = u.get('cache_creation') or {}
                    seen[key] = [thread, mid, d.get('timestamp'), m.get('model'), u.get('input_tokens') or 0,
                                 cc.get('ephemeral_5m_input_tokens') or 0, cc.get('ephemeral_1h_input_tokens') or 0,
                                 u.get('cache_creation_input_tokens') or 0, u.get('cache_read_input_tokens') or 0,
                                 out, d.get('entrypoint'), u.get('speed')]
                    order.append(key)
                elif out > rec[9]:
                    rec[9] = out
    except Exception:
        return path, None
    return path, [seen[k] for k in order]


if __name__ == '__main__':
    files = []
    for root, _, names in os.walk(P):
        files += [os.path.join(root, n) for n in names if n.endswith('.jsonl')]
    files.sort(key=os.path.getsize, reverse=True)
    bad = n = 0
    with Pool(8) as pool, open(OUT, 'w') as out:
        for i, (path, recs) in enumerate(pool.imap_unordered(one, files, chunksize=8)):
            if recs is None:
                bad += 1
                continue
            if recs:
                out.write(json.dumps({'f': path[len(P) + 1:], 'k': kind(path), 'r': recs}) + '\n')
                n += len(recs)
    print('files', len(files), 'unreadable', bad, 'requests', n)
