"""E5: an existing long chat with no checkpoint yet (first summarization = one batch of 30)."""
import os, sys
sys.path.insert(0, os.getcwd()); os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pyggie.settings")
import django; django.setup()
from django.db import connection
from django.test.utils import setup_test_environment
setup_test_environment(); connection.creation.create_test_db(verbosity=0)
from django.contrib.auth.models import User
from home import context, ollama
from home.models import Chat, Message
class R:
    def __init__(s, ok, st, text, js=None): s.ok, s.status_code, s.text, s._js = ok, st, text, js
    def json(s): return s._js
seen = []
def fake_post(url, json=None, **kw):
    need = int(len(json["messages"][0]["content"]) / 3.5); seen.append(need)
    if need > 4096: return R(False, 400, f"request ({need} tokens) exceeds the available context size (4096 tokens), try increasing it")
    return R(True, 200, "", {"message": {"content": "M" * 3000}})
ollama.requests.post = fake_post
u = User.objects.create(username="b"); c = Chat.objects.create(user=u, title="b")
for i in range(40):
    Message.objects.create(chat=c, role="user", content="q" * 400)
    Message.objects.create(chat=c, role="ai", content="a" * 3500)
for attempt in (1, 2, 3):
    try:
        _, through, changed = context.refresh_chat_memory(c, lambda p, t: ollama.summarize_history("m", p, t))
        print(f"attempt {attempt}: changed={changed}, through_id={through}, summarizer prompt={seen[-1]} tokens")
    except Exception as e:
        print(f"attempt {attempt}: EXCEPTION {str(e)[:90]}  (prompt={seen[-1]} tokens)")
