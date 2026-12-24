"""Scanner dei rinnovi: trova i calendari nuovi pubblicati dai gestori. Non pubblica niente.

Uso:
  python3 scanner.py regioni                 -> elenco JSON delle regioni con zone in scadenza
  python3 scanner.py scansiona <regione> <stato.json> <uscita.json>
  python3 scanner.py riepilogo <cartella esiti> <cartella stato> <RINNOVI.md>
"""
import json, re, sys, os, hashlib, datetime as dt, collections, concurrent.futures as cf
import urllib.request, urllib.error, urllib.parse, ssl, html, shutil, subprocess, tempfile

R = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OGGI = dt.date.today()
ANNO = OGGI.year + 1 if OGGI.month >= 9 else OGGI.year          # edizione cercata (2027 da settembre 2026)
PREC = ANNO - 1
ORIZZONTE = (OGGI + dt.timedelta(days=60)).isoformat()
UA = 'Mozilla/5.0 (EcoCalendario scanner rinnovi; info.ecocalendario@gmail.com)'
PAROLE = re.compile(r'calendar|raccolt|rifiut|ecocal|porta.a.porta|differenziat|conferiment|ritir', re.I)

REGIONI = {
 'Piemonte': 'AL AT BI CN NO TO VB VC', "Valle d'Aosta": 'AO',
 'Lombardia': 'BG BS CO CR LC LO MB MI MN PV SO VA', 'Trentino-Alto Adige': 'BZ TN',
 'Veneto': 'BL PD RO TV VE VI VR', 'Friuli-Venezia Giulia': 'GO PN TS UD', 'Liguria': 'GE IM SP SV',
 'Emilia-Romagna': 'BO FC FE MO PC PR RA RE RN', 'Toscana': 'AR FI GR LI LU MS PI PO PT SI',
 'Umbria': 'PG TR', 'Marche': 'AN AP FM MC PU', 'Lazio': 'FR LT RI RM VT', 'Abruzzo': 'AQ CH PE TE',
 'Molise': 'CB IS', 'Campania': 'AV BN CE NA SA', 'Puglia': 'BA BR BT FG LE TA', 'Basilicata': 'MT PZ',
 'Calabria': 'CS CZ KR RC VV', 'Sicilia': 'AG CL CT EN ME PA RG SR TP', 'Sardegna': 'CA NU OR SS SU VS CI OT OG',
}
PROV = {p: r for r, ps in REGIONI.items() for p in ps.split()}

def slug(s): return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')

def obiettivi():
    """Gestori con zone che scadono entro 60 giorni, raggruppati per regione."""
    ind = json.load(open(os.path.join(R, 'indice.json')))
    out = collections.defaultdict(lambda: collections.defaultdict(lambda: {'comuni': set(), 'zone': 0, 'scadenza': '9999', 'url': set()}))
    for c in ind['comuni']:
        reg = PROV.get(c.get('provincia'), 'Altro')
        for z in c['zone']:
            v = z.get('valido_al') or ''
            if not v or v >= ORIZZONTE: continue
            g = out[reg][c.get('gestore') or '?']
            g['comuni'].add(c['nome']); g['zone'] += 1; g['scadenza'] = min(g['scadenza'], v)
            try: f = json.load(open(os.path.join(R, z['file'])))
            except Exception: f = {}
            for u in re.findall(r'https?://[^\s|,;<>"]+', f.get('fonte', '') or ''):
                g['url'].add(u.rstrip(').'))
            if c.get('zone_url'): g['url'].add(c['zone_url'])
    return out

def scarica(u, metodo='GET', limite=4_000_000):
    req = urllib.request.Request(u, method=metodo, headers={'User-Agent': UA, 'Accept': '*/*'})
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
            corpo = r.read(limite) if metodo == 'GET' else b''
            return r.status, dict(r.headers), corpo, r.geturl()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), b'', u
    except Exception as e:
        return 0, {}, str(e)[:120].encode(), u

def e_pdf(u): return bool(re.search(r'\.pdf($|[?#])', u, re.I))

def varianti(u):
    """Lo stesso indirizzo con l'anno nuovo al posto del vecchio (2026->2027, _26->_27)."""
    vs = set()
    if str(PREC) in u: vs.add(u.replace(str(PREC), str(ANNO)))
    nome = u.rsplit('/', 1)[-1]                       # solo nel nome del file, tra separatori (es. _26.pdf, -26-)
    m = re.sub(r'(?<=[_\-])%02d(?=[_\-.])' % (PREC % 100), '%02d' % (ANNO % 100), nome)
    if m != nome and e_pdf(u): vs.add(u[:len(u) - len(nome)] + m)
    vs.discard(u); return vs

def link_pagina(base, corpo):
    testo = corpo.decode('utf-8', 'replace')
    for m in re.finditer(r'<a\b[^>]*href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', testo, re.I | re.S):
        href = html.unescape(m.group(1)).strip()
        if href.startswith(('mailto:', 'tel:', 'javascript:', '#')): continue
        ancora = re.sub(r'<[^>]+>', ' ', m.group(2)); ancora = html.unescape(re.sub(r'\s+', ' ', ancora)).strip()
        yield urllib.parse.urljoin(base, href), ancora

@__import__('functools').lru_cache(maxsize=None)
def pdf_del_nuovo_anno(u):
    """True se il PDF esiste e il testo parla dell'anno nuovo (non solo il nome del file).
    Senza testo estraibile (PDF immagine) resta candidato: lo verifica una persona."""
    s, _, corpo, _ = scarica(u, 'GET', 40_000_000)
    if s != 200 or not corpo[:1024].lstrip().startswith(b'%PDF'): return False
    if not shutil.which('pdftotext'): return True
    with tempfile.NamedTemporaryFile(suffix='.pdf') as t:
        t.write(corpo); t.flush()
        try: testo = subprocess.run(['pdftotext', '-l', '6', t.name, '-'], capture_output=True, timeout=60).stdout.decode('utf-8', 'replace')
        except Exception: return True
    if len(testo.strip()) < 200: return True
    return str(ANNO) in testo

_L = __import__('threading').Lock()
def _agg(l, x):
    with _L: l.append(x)
def _agg_set(st, x):
    with _L: st.add(x)

def scansiona_gestore(nome, g, stato):
    """Restituisce l'esito del gestore e aggiorna lo stato (impronte dei PDF, link già visti)."""
    st = stato.setdefault(slug(nome), {'pdf': {}, 'link': []})
    visti = set(st['link']); trovati = []; modificati = []; errori = 0; controllati = 0
    import threading
    blocco = threading.Lock()
    def una(u):
        nonlocal controllati, errori
        with blocco: controllati += 1
        if e_pdf(u):
            for v in varianti(u):
                # solo un PDF vero: alcuni server rispondono 200 con 0 byte o con una pagina d'errore
                if pdf_del_nuovo_anno(v):
                    _agg(trovati, {'url': v, 'motivo': f'stesso indirizzo con {ANNO}'})
            s, h, corpo, _ = scarica(u, 'HEAD')
            if s in (403, 405): s, h, corpo, _ = scarica(u, 'GET', 1)
            if s == 200:
                firma = '|'.join(h.get(k, '') for k in ('ETag', 'Last-Modified', 'Content-Length'))
                vecchia = st['pdf'].get(u)
                if vecchia and firma and vecchia != firma: _agg(modificati, u)
                if firma: st['pdf'][u] = firma
            else:
                with blocco: errori += 1
        else:
            s, h, corpo, fin = scarica(u)
            if s != 200:
                with blocco: errori += 1
                return
            for link, ancora in link_pagina(fin, corpo):
                chiave = link
                testo = link + ' ' + ancora
                # i link di navigazione dei calendari online (?year=2027&month=1) non sono calendari nuovi
                if re.search(r'[?&](year|anno|y)=%d' % ANNO, link) and str(ANNO) not in ancora: continue
                if str(ANNO) in testo and (PAROLE.search(testo) or e_pdf(link)):
                    if e_pdf(link) and not pdf_del_nuovo_anno(link): continue
                    if not any(t['url'] == link for t in trovati):
                        _agg(trovati, {'url': link, 'motivo': (ancora[:80] or 'link con ' + str(ANNO)), 'nuovo': chiave not in visti})
                if e_pdf(link) and PAROLE.search(testo): _agg_set(visti, chiave)
    with cf.ThreadPoolExecutor(6) as ex: list(ex.map(una, sorted(g['url'])))
    st['link'] = sorted(visti)[-3000:]
    # fonte senza PDF (portale o pagina online del gestore): le date nuove stanno dentro la pagina, vanno lette lì
    portale = bool(g['url']) and not any(e_pdf(u) for u in g['url'])
    stato_txt = 'uscito' if trovati else ('modificato' if modificati else ('irraggiungibile' if errori == controllati and controllati else ('portale' if portale else 'non ancora')))
    return {'gestore': nome, 'comuni': len(g['comuni']), 'zone': g['zone'], 'scadenza': g['scadenza'],
            'stato': stato_txt, 'trovati': trovati[:10], 'modificati': modificati[:5],
            'fonti': sorted(g['url'])[:3], 'controllati': controllati, 'errori': errori, 'quando': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}

def main():
    cmd = sys.argv[1]
    if cmd == 'regioni':
        print(json.dumps(sorted(obiettivi().keys()), ensure_ascii=False)); return
    if cmd == 'scansiona':
        reg, f_stato, f_out = sys.argv[2:5]
        stato = json.load(open(f_stato)) if os.path.exists(f_stato) else {}
        gest = obiettivi().get(reg, {})
        with cf.ThreadPoolExecutor(8) as ex:
            esiti = list(ex.map(lambda kv: scansiona_gestore(kv[0], kv[1], stato), gest.items()))
        json.dump(stato, open(f_stato, 'w'), ensure_ascii=False, indent=1)
        json.dump({'regione': reg, 'esiti': esiti}, open(f_out, 'w'), ensure_ascii=False, indent=1)
        print(reg, collections.Counter(e['stato'] for e in esiti)); return
    if cmd == 'riepilogo':
        cart, cart_stato, f_md = sys.argv[2:5]
        regs = [json.load(open(os.path.join(cart, f))) for f in sorted(os.listdir(cart)) if f.endswith('.json')]
        prima = {}
        f_prec = os.path.join(cart_stato, 'esiti.json')
        if os.path.exists(f_prec):
            for r in json.load(open(f_prec)): 
                for e in r['esiti']: prima[(r['regione'], e['gestore'])] = e
        # conserva la data in cui il gestore è risultato «uscito» la prima volta
        nuovi = []
        for r in regs:
            for e in r['esiti']:
                p = prima.get((r['regione'], e['gestore']), {})
                if e['stato'] == 'uscito':
                    e['dal'] = p.get('dal') if p.get('stato') == 'uscito' else e['quando'][:10]
                    if p.get('stato') != 'uscito': nuovi.append((r['regione'], e))
        json.dump(regs, open(f_prec, 'w'), ensure_ascii=False, indent=1)
        tutti = sorted(((r['regione'], e) for r in regs for e in r['esiti']), key=lambda x: (x[1]['scadenza'], -x[1]['comuni']))
        cont = collections.Counter(e['stato'] for _, e in tutti)
        com = collections.Counter(); [com.update({e['stato']: e['comuni']}) for _, e in tutti]
        ic = {'uscito': '🟢', 'modificato': '🟡', 'portale': '🔵', 'non ancora': '⚪', 'irraggiungibile': '🔴'}
        L = [f'# Rinnovi {ANNO} — stato dello scanner', '',
             f'Ultimo giro: {tutti[0][1]["quando"] if tutti else "-"}. Gestori con zone in scadenza entro 60 giorni: **{len(tutti)}**.', '',
             '| Stato | Gestori | Comuni |', '|---|---|---|']
        for s in ('uscito', 'modificato', 'portale', 'non ancora', 'irraggiungibile'):
            L.append(f'| {ic[s]} {s} | {cont[s]} | {com[s]} |')
        L += ['', '🟢 uscito: trovato un link o un PDF con l\'anno nuovo, **da verificare a mano** prima di trascrivere. '
              '🟡 modificato: il PDF già usato è cambiato sul server (possibile avviso o correzione). '
              '🔵 portale: la fonte è una pagina online senza PDF, le date dell\'anno nuovo **vanno lette lì** e caricate. '
              '🔴 irraggiungibile: nessuna fonte risponde, serve un controllo a mano.', '',
              '| Regione | Gestore | Comuni | Zone | Scadenza | Stato | Cosa ha trovato |', '|---|---|---|---|---|---|---|']
        for reg, e in tutti:
            cosa = '<br>'.join(f'[{html.escape(t["motivo"][:60])}]({t["url"]})' for t in e['trovati'][:4])
            if not cosa and e['modificati']: cosa = '<br>'.join(f'[PDF cambiato]({u})' for u in e['modificati'][:3])
            if not cosa and e['stato'] == 'portale': cosa = '<br>'.join(f'[pagina online]({u})' for u in e.get('fonti', [])[:3])
            if not cosa and e['stato'] == 'irraggiungibile': cosa = f'{e["errori"]}/{e["controllati"]} fonti senza risposta'
            L.append(f'| {reg} | {e["gestore"]} | {e["comuni"]} | {e["zone"]} | {e["scadenza"]} | {ic[e["stato"]]} {e["stato"]}{" dal " + e["dal"] if e.get("dal") else ""} | {cosa} |')
        open(f_md, 'w').write('\n'.join(L) + '\n')
        json.dump([{'regione': r, 'gestore': e['gestore'], 'comuni': e['comuni'], 'trovati': e['trovati'][:3]} for r, e in nuovi],
                  open(os.path.join(cart_stato, 'nuovi.json'), 'w'), ensure_ascii=False, indent=1)
        print(cont, 'nuovi:', len(nuovi))

if __name__ == '__main__': main()
