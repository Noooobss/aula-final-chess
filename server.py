"""Servidor de xadrez do Aula Final (protocolo em ../spec/chess-server.md).

Reproduz o que o jogo do Unity fazia:
  - análise (avaliação + melhor lance): Stockfish em força máxima;
  - lance do professor: livro de aberturas (book.txt, o mesmo do Unity) e depois
      friendly -> todos os lances avaliados a profundidade 4 + ruído (45 cp até o lance 20, 28 cp depois),
      brutal   -> Stockfish em força total;
  - regras: lances legais, xeque, mate, empates e a regra de "sacrifício".

Só usa a biblioteca padrão + python-chess. Variáveis de ambiente:
  PORT (padrão 7860), STOCKFISH (caminho do executável), API_TOKEN (se definido, exige o header X-Token),
  ENGINES (quantos processos de análise em paralelo, padrão 2), HASH (MB por motor, padrão 64).
"""
import json, os, queue, random, shutil, threading, time, urllib.parse, urllib.request, urllib.error
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import chess
import chess.engine

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('PORT', '7860'))
TOKEN = os.environ.get('API_TOKEN', '')
SF = os.environ.get('STOCKFISH') or shutil.which('stockfish') or '/usr/games/stockfish'
N_ENGINES = max(1, int(os.environ.get('ENGINES', '2')))
HASH = max(1, int(os.environ.get('HASH', '64')))   # MB por motor (máquinas pequenas: 16)
# Análise por PROFUNDIDADE (não por tempo): em máquina fraca (0,1 CPU) o tempo rende pouca busca e a nota fica aleatória.
DEPTH = int(os.environ.get('DEPTH', '14'))            # modo normal
DEPTH_HARD = int(os.environ.get('DEPTH_HARD', '16'))  # modo brutal
CAP = float(os.environ.get('CAP', '4'))               # teto de segundos por análise
CAP_HARD = float(os.environ.get('CAP_HARD', '6'))
CLOUD = os.environ.get('CLOUD_EVAL', '1') == '1'      # usa a análise pronta (profunda) do Lichess quando existe
MATE = 10000
VAL = {chess.PAWN: 100, chess.KNIGHT: 300, chess.BISHOP: 300, chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 0}

BOOK = [l.split() for l in open(os.path.join(HERE, 'book.txt')) if l.strip()]


def _theory():
    """Posições de teoria de abertura (Lichess chess-openings, CC0): lance que cai nelas é "livro"."""
    s = set()
    path = os.path.join(HERE, 'openings.txt')
    if not os.path.exists(path):
        return s
    for line in open(path):
        if line.startswith('#') or not line.strip():
            continue
        b = chess.Board()
        for u in line.split():
            b.push_uci(u)
            s.add(b.epd())
    return s


THEORY = _theory()


# ---------------- motores ----------------
class Pool:
    """Processos do Stockfish reaproveitados entre pedidos (abrir um a cada pedido é lento)."""

    def __init__(self, n, options):
        self.options = options
        self.q = queue.Queue()
        for _ in range(n):
            self.q.put(None)   # criados sob demanda

    def _open(self):
        e = chess.engine.SimpleEngine.popen_uci(SF)
        e.configure(self.options)
        return e

    def run(self, fn):
        e = self.q.get()
        try:
            if e is None:
                e = self._open()
            return fn(e)
        except (chess.engine.EngineTerminatedError, chess.engine.EngineError, BrokenPipeError):
            try:
                e.quit()
            except Exception:
                pass
            e = None
            raise
        finally:
            self.q.put(e)


judge = Pool(N_ENGINES, {'Threads': 1, 'Hash': HASH})


def cp_of(score: chess.engine.PovScore, turn) -> int:
    s = score.pov(turn)
    if s.is_mate():
        return MATE if s.mate() > 0 else -MATE
    return max(-MATE + 1, min(MATE - 1, s.score()))


# ---------------- análise ----------------
_cache, _clock = OrderedDict(), threading.Lock()


def cloud_eval(b):
    """Avaliação profunda (>= 18) do banco do Lichess para posições conhecidas (aberturas). None se não houver."""
    if not CLOUD:
        return None
    key = ' '.join(b.fen().split()[:4])
    with _clock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    r, store = None, True
    try:
        url = 'https://lichess.org/api/cloud-eval?' + urllib.parse.urlencode({'fen': b.fen(), 'multiPv': 1})
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'aula-final-chess'}), timeout=1.5) as h:
            d = json.loads(h.read())
        pv = d['pvs'][0]
        mv = chess.Move.from_uci(pv['moves'].split()[0])
        if mv in b.legal_moves and d.get('depth', 0) >= 18:
            cpw = (MATE if pv['mate'] > 0 else -MATE) if 'mate' in pv else pv['cp']   # Lichess: visão das brancas
            r = (cpw if b.turn == chess.WHITE else -cpw, mv.uci(), d.get('depth', 0))
    except urllib.error.HTTPError as e:
        store = e.code == 404   # 404 = posição sem análise; outros erros (limite) não ficam guardados
    except Exception:
        store = False
    if store:
        with _clock:
            _cache[key] = r
            if len(_cache) > 20000:
                _cache.popitem(last=False)
    return r


def evaluate(b, ms):
    """(cp do lado que joga, melhor lance, profundidade, fonte)."""
    c = cloud_eval(b)
    if c:
        return c[0], c[1], c[2], 'cloud'
    hard = ms >= 2000
    lim = chess.engine.Limit(depth=DEPTH_HARD if hard else DEPTH, time=CAP_HARD if hard else CAP)
    info = judge.run(lambda e: e.analyse(b, lim, multipv=1))[0]
    best = info['pv'][0].uci() if info.get('pv') else None
    return cp_of(info['score'], b.turn), best, info.get('depth', 0), 'sf'


# ---------------- regras ----------------
def build(moves, fen=None):
    b = chess.Board()
    if fen:   # item "trocar peça": a partida continua de uma posição montada
        try:
            b = chess.Board(fen)
        except ValueError:
            raise ValueError('bad_position')
        if not b.is_valid():
            raise ValueError('bad_position')
    for u in moves:
        m = chess.Move.from_uci(u)
        if m not in b.legal_moves:
            raise ValueError('illegal move ' + u)
        b.push(m)
    return b


def legal_list(b):
    out = []
    for m in b.legal_moves:
        if m.promotion and m.promotion != chess.QUEEN:
            continue   # como no jogo original: promoção é sempre dama
        out.append(m.uci())
    return out


def state_of(b):
    if b.is_checkmate():
        return 1
    if b.is_stalemate() or b.halfmove_clock >= 100 or b.is_insufficient_material() or b.is_repetition(3):
        return 2
    return 0


def is_sac(moves, uci, fen=None):
    """Regra do original: peça (≥300) que vai para uma casa atacada pelas pretas, perdendo ≥200 de material,
    e a casa não é defendida pelas brancas ou o menor atacante legal vale menos que a peça."""
    if not moves or moves[-1] != uci:
        return False
    before = build(moves[:-1], fen)
    m = chess.Move.from_uci(uci)
    piece = before.piece_at(m.from_square)
    if piece is None:
        return False
    pv = VAL[m.promotion] if m.promotion else VAL[piece.piece_type]
    if pv < 300:
        return False
    cap = before.piece_at(m.to_square)
    cv = VAL[cap.piece_type] if cap else (100 if before.is_en_passant(m) else 0)
    after = before.copy(stack=False)
    after.push(m)
    to = m.to_square
    them = after.turn   # quem joga agora (as pretas, se o lance foi das brancas)
    if not after.is_attacked_by(them, to) or pv - cv < 200:
        return False
    defended = after.is_attacked_by(not them, to)
    atk = [VAL[after.piece_at(x.from_square).piece_type] for x in after.legal_moves if x.to_square == to]
    if not atk:
        return False
    return (not defended) or min(atk) < pv


# ---------------- lances do professor ----------------
def book_pick(b, moves, rng):
    opts = [ln[len(moves)] for ln in BOOK if len(ln) > len(moves) and ln[:len(moves)] == moves]
    legal = {m.uci() for m in b.legal_moves}
    while opts:
        u = rng.choice(opts)
        if u in legal:
            return u
        opts = [o for o in opts if o != u]
    return None


def weak_pick(b, ply, rng, elo=1400):
    """Unity: Eng.WeakPick(p, 4, ply < 20 ? 45 : 28, rng) — avalia cada lance e soma ruído uniforme.
    elo < 1400: mais ruído e às vezes um lance qualquer (100 = quase aleatório)."""
    t = max(0.0, min(1.0, (1400 - elo) / 1300))
    if t > 0 and rng.random() < 0.45 * t ** 1.5:
        return rng.choice(list(b.legal_moves)).uci()
    noise = (45 if ply < 20 else 28) + 900 * t ** 1.4
    depth, n = 4, b.legal_moves.count()
    if elo > 1400:   # 1400..2000: busca mais funda, menos ruído e só entre os melhores lances
        u = min(1.0, (elo - 1400) / 600)
        depth, noise, n = 5 + int(round(5 * u)), 40 * (1 - u) + 6, min(n, 6)
    infos = judge.run(lambda e: e.analyse(b, chess.engine.Limit(depth=depth), multipv=n))
    best, bs = None, -1e18
    for info in infos:
        if 'pv' not in info or not info['pv']:
            continue
        sc = cp_of(info['score'], b.turn) + noise * rng.random()
        if sc > bs:
            bs, best = sc, info['pv'][0]
    return best.uci() if best else next(iter(b.legal_moves)).uci()


def teacher_move(b, moves, play, fen=None):
    rng = random.Random(int(play.get('seed') or 0))
    u = None if fen else book_pick(b, moves, rng)
    if u:
        return u
    ms = max(50, min(5000, int(play.get('ms') or 1000)))
    if play.get('strength') == 'brutal':
        # força total, só no Brutal (sem limite de Elo)
        r = judge.run(lambda e: e.play(b, chess.engine.Limit(time=max(ms, 800) / 1000)))
        return r.move.uci()
    elo = max(100, min(2000, int(play.get('elo') or 1400)))
    return weak_pick(b, len(moves), rng, elo)


# ---------------- revisão da partida (ranking) ----------------
REVIEW_LIMIT = chess.engine.Limit(depth=int(os.environ.get('REVIEW_DEPTH', '12')), time=float(os.environ.get('REVIEW_CAP', '0.25')))


def review(moves, fen=None):
    """Avalia todas as posições da partida (cp na visão das BRANCAS) e o melhor lance de cada uma."""
    b = chess.Board(fen) if fen else chess.Board()
    boards = [b.copy(stack=False)]
    for u in moves[:240]:
        b.push(chess.Move.from_uci(u))
        boards.append(b.copy(stack=False))

    def ev(i):
        bb = boards[i]
        if bb.is_checkmate():
            return (-MATE if bb.turn == chess.WHITE else MATE), None
        if bb.is_stalemate() or bb.is_insufficient_material():
            return 0, None
        c = cloud_eval(bb) if i < 24 else None   # aberturas: análise pronta do Lichess
        if c:
            cp, best = c[0], c[1]
        else:
            info = judge.run(lambda e: e.analyse(bb, REVIEW_LIMIT))
            cp = cp_of(info['score'], bb.turn)
            best = info['pv'][0].uci() if info.get('pv') else None
        return (cp if bb.turn == chess.WHITE else -cp), best

    with ThreadPoolExecutor(max_workers=N_ENGINES) as ex:
        out = list(ex.map(ev, range(len(boards))))
    return {'evals': [o[0] for o in out], 'best': [o[1] for o in out]}


# ---------------- pedido ----------------
def handle(req):
    moves = req.get('moves') or []
    if not isinstance(moves, list) or len(moves) > 600:
        return {'ok': False, 'err': 'bad_request'}
    fen = req.get('fen') or None
    if fen is not None and (not isinstance(fen, str) or len(fen) > 100):
        return {'ok': False, 'err': 'bad_position'}
    try:
        b = build(moves, fen)
    except ValueError as e:
        return {'ok': False, 'err': str(e)}
    if req.get('review'):
        return {'ok': True, 'state': state_of(b), 'turn': 'w' if b.turn == chess.WHITE else 'b', 'review': review(moves, fen), 'v': 3}
    res = {'ok': True, 'external': True, 'fen': b.fen(), 'legal': legal_list(b), 'inCheck': b.is_check(),
           'state': state_of(b), 'v': 3}   # v2: aceita "fen" (item de trocar peça); v3: "review"
    if moves and b.epd() in THEORY:
        res['book'] = True
    if res['state'] == 0 and req.get('analyse'):
        ms = max(50, min(5000, int(req['analyse'])))
        cp, best, depth, src = evaluate(b, ms)
        res['cp'], res['depth'], res['src'] = cp, depth, src
        if best:
            res['best'] = best
    elif res['state'] == 1:
        res['cp'] = -MATE
    elif res['state'] == 2:
        res['cp'] = 0
    if res['state'] == 0 and isinstance(req.get('play'), dict):
        res['play'] = teacher_move(b, moves, req['play'], fen)
    if isinstance(req.get('sac'), str):
        res['sac'] = is_sac(moves, req['sac'], fen)
    return res


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):   # página de saúde (e para "acordar" o servidor)
        self._send(200, {'ok': True, 'service': 'aula-final-chess', 'engine': os.path.basename(SF)})

    def do_POST(self):
        if TOKEN and self.headers.get('X-Token') != TOKEN:
            return self._send(401, {'ok': False, 'err': 'unauthorized'})
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n > 20000:
                return self._send(413, {'ok': False, 'err': 'too_large'})
            req = json.loads(self.rfile.read(n) or b'{}')
            t = time.time()
            res = handle(req)
            res['ms'] = int((time.time() - t) * 1000)
            self._send(200, res)
        except Exception as e:   # nunca derruba o servidor
            self._send(200, {'ok': False, 'err': 'server: %s' % e})

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    # aquece os motores (carregar a rede neural do Stockfish leva alguns segundos)
    for _ in range(N_ENGINES):
        threading.Thread(target=lambda: judge.run(lambda e: e.analyse(chess.Board(), chess.engine.Limit(time=0.05)))).start()
    print('Aula Final chess server na porta %d (stockfish: %s, token: %s)' % (PORT, SF, 'sim' if TOKEN else 'não'), flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
