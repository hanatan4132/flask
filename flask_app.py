"""
app.py  ── Flask 主程式
"""

from flask import Flask, render_template, jsonify, request
import time
import os
import threading
import logging
from collections import deque
from datetime import datetime
from fetchers import ALL_FETCHERS, EXCHANGE_IDS, fetch_all

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

UPDATE_INTERVAL = 120   # 秒

# ─── 全局資料容器 ──────────────────────────────────────────────────────────────

global_data_store = {
    "timestamp": 0,
    "rates": [],
    "status": "initializing",
    "last_success": None,
    "error_msg": None,
    "exchange_stats": {}   # {exchange: count}
}

_bg_thread = None
_thread_lock = threading.Lock()
_ai_rate_lock = threading.Lock()
_ai_request_times = deque()
_ai_slots = threading.BoundedSemaphore(2)
AI_CHAT_LIMIT_PER_MINUTE = max(1, int(os.environ.get('AI_CHAT_LIMIT_PER_MINUTE', '4')))

# ─── 後台更新任務 ──────────────────────────────────────────────────────────────

def aggregate(raw: dict) -> list:
    """
    raw: {exchange: [{'symbol','rate','time'}, ...]}
    → [{'symbol': 'BTC', '<ex>_rate': float|None, '<ex>_time': str}, ...]
    """
    agg = {}

    for exchange, items in raw.items():
        for item in items:
            sym = item['symbol']
            if sym not in agg:
                agg[sym] = {'symbol': sym}
                for ex in EXCHANGE_IDS:
                    agg[sym][f'{ex}_rate'] = None
                    agg[sym][f'{ex}_time'] = '-'
            agg[sym][f'{exchange}_rate'] = item['rate']
            agg[sym][f'{exchange}_time'] = item.get('time', '-')

    final = list(agg.values())
    final.sort(key=lambda x: x.get('binance_rate') if x.get('binance_rate') is not None else 999)
    return final


def update_loop():
    logger.info("後台更新執行緒已啟動")
    while True:
        try:
            logger.info("開始抓取所有交易所...")
            raw = fetch_all()

            stats = {ex: len(data) for ex, data in raw.items()}
            final_list = aggregate(raw)

            if final_list:
                global_data_store['rates'] = final_list
                global_data_store['timestamp'] = time.time()
                global_data_store['last_success'] = datetime.now().strftime('%H:%M:%S')
                global_data_store['status'] = 'updated'
                global_data_store['exchange_stats'] = stats
                logger.info(f"更新成功: {len(final_list)} 幣種，各所筆數: {stats}")
            else:
                global_data_store['status'] = 'empty'
                global_data_store['error_msg'] = '全部交易所皆無資料'

        except Exception as e:
            logger.error(f"後台更新崩潰: {e}")
            global_data_store['status'] = 'error'
            global_data_store['error_msg'] = str(e)

        time.sleep(UPDATE_INTERVAL)


def start_background_thread():
    global _bg_thread
    with _thread_lock:
        if _bg_thread is None or not _bg_thread.is_alive():
            _bg_thread = threading.Thread(target=update_loop, daemon=True)
            _bg_thread.start()

# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    start_background_thread()
    return render_template('index.html', exchanges=EXCHANGE_IDS)


@app.route('/api/rates')
def api_rates():
    start_background_thread()
    return jsonify({
        'count': len(global_data_store['rates']),
        'data': global_data_store['rates'],
        'updated_at': global_data_store['last_success'] or '初始載入中...',
        'status': global_data_store['status'],
        'exchange_stats': global_data_store.get('exchange_stats', {})
    })


@app.route('/api/upload_data', methods=['POST'])
def upload_data():
    """給 Android Worker 推送用（保留相容）"""
    from flask import request
    secret = request.headers.get('X-Api-Key', '')
    if secret != os.environ.get('API_SECRET', '4132'):
        return jsonify({'error': 'unauthorized'}), 401
    payload = request.get_json(force=True)
    if payload and payload.get('data'):
        global_data_store['rates'] = payload['data']
        global_data_store['last_success'] = payload.get('updated_at', '?')
        global_data_store['status'] = 'updated'
    return jsonify({'ok': True})


@app.route('/api/ai/chat', methods=['POST'])
def ai_chat():
    """AI endpoint; reads the same in-memory rates as /api/rates."""
    payload = request.get_json(silent=True) or {}
    question = payload.get('message')
    if not isinstance(question, str) or not question.strip():
        return jsonify({'error': 'message 必須是非空字串'}), 400
    now = time.monotonic()
    with _ai_rate_lock:
        while _ai_request_times and now - _ai_request_times[0] >= 60:
            _ai_request_times.popleft()
        if len(_ai_request_times) >= AI_CHAT_LIMIT_PER_MINUTE:
            return jsonify({
                'error': 'AI 聊天請求較頻繁，請稍等一分鐘再試。',
                'retry_after': 60,
            }), 429
        _ai_request_times.append(now)
    if not _ai_slots.acquire(blocking=False):
        return jsonify({'error': '目前 AI 請求較多，請稍後再試。'}), 503
    try:
        from ai_agent import run_agent
        result = run_agent(question.strip()[:4000], list(global_data_store['rates']))
        return jsonify(result)
    except RuntimeError as exc:
        status = 503 if 'GEMINI_API_KEY' in str(exc) else 502
        logger.warning('AI agent unavailable: %s', exc)
        return jsonify({'error': str(exc)}), status
    except Exception as exc:
        if 'RESOURCE_EXHAUSTED' in str(exc).upper() or '429' in str(exc):
            logger.warning('Gemini rate limit reached: %s', exc)
            return jsonify({
                'error': 'Gemini 免費額度或速率限制已達上限，請稍後再試；可至 Google AI Studio 查看此專案的 Rate Limit。',
            }), 429
        logger.exception('AI request failed')
        return jsonify({'error': 'AI 分析暫時失敗，請稍後再試。'}), 502
    finally:
        _ai_slots.release()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
