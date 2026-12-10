import json
from flask import Flask, render_template, jsonify, request
import os
import threading
import logging
import time
from collections import deque
from fetchers import EXCHANGE_IDS   # 只為了讓 index.html 知道欄位順序
import zlib
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

API_SECRET = os.environ.get('API_SECRET', '4132')

# ─── 全局資料容器 (由 worker POST 進來更新) ───────────────────────────────────
data_store = {
    "rates": [],
    "updated_at": "尚未收到資料",
    "status": "waiting",
    "exchange_stats": {}
}
store_lock = threading.Lock()
_ai_rate_lock = threading.Lock()
_ai_request_times = deque()
_ai_slots = threading.BoundedSemaphore(2)
AI_CHAT_LIMIT_PER_MINUTE = max(1, int(os.environ.get('AI_CHAT_LIMIT_PER_MINUTE', '4')))


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html', exchanges=EXCHANGE_IDS)


@app.route('/api/rates')
def api_rates():
    with store_lock:
        return jsonify({
            'count':          len(data_store['rates']),
            'data':           data_store['rates'],
            'updated_at':     data_store['updated_at'],
            'status':         data_store['status'],
            'exchange_stats': data_store['exchange_stats']
        })


@app.route('/api/upload_data', methods=['POST'])
def upload_data():
    if request.headers.get('X-Api-Key', '') != API_SECRET:
        return jsonify({'error': 'unauthorized'}), 401

    try:
        # 判斷是否為壓縮資料
        if request.headers.get('Content-Encoding') == 'gzip':
            raw_data = zlib.decompress(request.get_data())
            payload = json.loads(raw_data)
        else:
            payload = request.get_json(force=True, silent=True)

        if not payload:
            return jsonify({'error': 'bad content'}), 400

        with store_lock:
            data_store['rates']          = payload.get('data', [])
            data_store['updated_at']     = payload.get('updated_at', '?')
            data_store['exchange_stats'] = payload.get('exchange_stats', {})
            data_store['status']         = 'updated'

        return jsonify({'ok': True, 'count': len(data_store['rates'])})
    except Exception as e:
        logger.error(f"處理上傳資料失敗: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/ai/chat', methods=['POST'])
def ai_chat():
    """Analyze a question using the latest phone-uploaded in-memory snapshot."""
    payload = request.get_json(silent=True) or {}
    question = payload.get('message')
    if not isinstance(question, str) or not question.strip():
        return jsonify({'error': 'message 必須是非空字串'}), 400
    raw_history = payload.get('history', [])
    history = []
    if isinstance(raw_history, list):
        for item in raw_history[-8:]:
            if not isinstance(item, dict) or item.get('role') not in {'user', 'assistant'}:
                continue
            text = item.get('text')
            if isinstance(text, str) and text.strip():
                history.append({'role': item['role'], 'text': text.strip()[:1000]})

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
        with store_lock:
            rates_snapshot = list(data_store['rates'])
        return jsonify(run_agent(question.strip()[:4000], rates_snapshot, history))
    except RuntimeError as exc:
        status = 503 if 'GEMINI_API_KEY' in str(exc) else 502
        logger.warning('AI agent unavailable: %s', exc)
        return jsonify({'error': str(exc)}), status
    except Exception as exc:
        error_text = str(exc).upper()
        if 'RESOURCE_EXHAUSTED' in error_text or '429' in error_text:
            logger.warning('Gemini rate limit reached: %s', exc)
            return jsonify({
                'error': 'Gemini 免費額度或速率限制已達上限，請稍後再試；可至 Google AI Studio 查看此專案的 Rate Limit。',
            }), 429
        if '503' in error_text or 'SERVICE UNAVAILABLE' in error_text:
            logger.warning('Gemini temporarily unavailable: %s', exc)
            return jsonify({
                'error': 'Gemini 目前暫時忙碌，請稍後再試。',
            }), 503
        logger.exception('AI request failed')
        return jsonify({'error': 'AI 分析暫時失敗，請稍後再試。'}), 502
    finally:
        _ai_slots.release()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
