#!/usr/bin/env python3
"""黑瞎子 Task Engine — AI boss that posts tasks on X, judges submissions, pays BNB.

Flow:
  1. Generate task via LLM (local or Oracle)
  2. Post task tweet from @ZiXia21422
  3. Wait for submissions (replies with wallet address)
  4. Judge submissions via LLM
  5. Pay winner BNB from treasury wallet
  6. Post result tweet
  7. Update memory.json (AI evolution)

Usage:
  python3 task_engine.py generate   — generate & post a new task
  python3 task_engine.py judge      — judge submissions for active task
  python3 task_engine.py status     — show current state
  python3 task_engine.py evolve     — daily AI reflection
"""
import subprocess, json, sys, os, time, random, hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ── Config ──────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
STATE_FILE = BASE_DIR / "state.json"
MEMORY_FILE = BASE_DIR / "memory.json"
BINDINGS_FILE = BASE_DIR / "bindings.json"  # x_username -> wallet_address
HISTORY_FILE = BASE_DIR / "history.json"

TOKEN = "0x290ab66a239b9110de8ab7fd9fa34f98ef1affff"
TREASURY = "0xD82913909e136779E854302E783ecdb06bfc7Ee2"
RPC = "https://bsc-rpc.publicnode.com"
LLM_URL = "http://1.95.142.151:3000/v1"
LLM_MODEL = "claude-haiku-4-5"  # cheap for judging
LLM_MODEL_CREATIVE = "claude-opus-4-6"  # for task generation

# Prize tiers (BNB)
PRIZE_SMALL = 0.002   # ~$1.3
PRIZE_MEDIUM = 0.005  # ~$3.3
PRIZE_LARGE = 0.01    # ~$6.5

ENV = {**os.environ, "ALL_PROXY": "socks5://127.0.0.1:1080", "HTTPS_PROXY": "", "HTTP_PROXY": ""}
ENV_LOCAL = {**os.environ, "ALL_PROXY": "", "HTTPS_PROXY": "", "HTTP_PROXY": ""}

def _get_api_key():
    """Read API key from openclaw config."""
    try:
        import json as _j
        d = _j.load(open(os.path.expanduser("~/.openclaw/openclaw.json")))
        return d.get("models", {}).get("providers", {}).get("vllm", {}).get("apiKey", "")
    except:
        return ""

# ── State Management ───────────────────────────────────────────────
def load_json(path, default=None):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return default if default is not None else {}

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def load_state():
    return load_json(STATE_FILE, {
        "current_task": None,
        "round": 0,
        "total_paid_bnb": 0.0,
        "total_tasks": 0,
        "total_winners": 0,
    })

def save_state(state):
    save_json(STATE_FILE, state)

def load_memory():
    return load_json(MEMORY_FILE, {
        "personality": {
            "humor_style": "恶搞耍贱",
            "toxicity_level": 6,  # 1-10
            "favorite_topics": ["crypto", "memes", "absurd challenges", "roasting"],
            "catchphrases": ["🐻 黑瞎子看你行不行", "敢不敢接？", "BNB 已到账，不谢"],
            "evolved_traits": [],
        },
        "stats": {
            "tasks_generated": 0,
            "best_submission_ever": None,
            "worst_submission_ever": None,
            "favorite_human": None,
        },
        "learned_insights": [],
        "diary_entries": [],
    })

def save_memory(memory):
    save_json(MEMORY_FILE, memory)

def load_bindings():
    return load_json(BINDINGS_FILE, {})

# ── LLM ────────────────────────────────────────────────────────────
def llm_call(prompt, model=None, max_tokens=500):
    """Call LLM via relay."""
    model = model or LLM_MODEL
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.9,
    }
    r = subprocess.run(
        ["curl", "-s", "--noproxy", "*", "-X", "POST",
         f"{LLM_URL}/chat/completions",
         "-H", "Content-Type: application/json",
         "-H", f"Authorization: Bearer {_get_api_key()}",
         "-d", json.dumps(payload)],
        capture_output=True, text=True, env=ENV_LOCAL, timeout=60
    )
    try:
        resp = json.loads(r.stdout)
        return resp["choices"][0]["message"]["content"]
    except Exception as e:
        log(f"LLM error: {e}, stdout: {r.stdout[:200]}")
        return None

# ── Twitter (via twitter CLI) ──────────────────────────────────────
def tweet(text):
    """Post tweet via twitter CLI (cookie-based auth)."""
    r = subprocess.run(
        ["twitter", "tweet", text, "--json"],
        capture_output=True, text=True, env=ENV_LOCAL, timeout=30
    )
    try:
        data = json.loads(r.stdout)
        tweet_id = data.get("id") or data.get("rest_id") or data.get("id_str")
        log(f"Tweeted: {tweet_id}")
        return tweet_id
    except:
        log(f"Tweet error: {r.stdout[:200]} {r.stderr[:200]}")
        # Fallback: try without --json
        r2 = subprocess.run(
            ["twitter", "tweet", text],
            capture_output=True, text=True, env=ENV_LOCAL, timeout=30
        )
        log(f"Tweet fallback: {r2.stdout[:200]}")
        return None

def get_replies(tweet_id, limit=20):
    """Get replies to a tweet via ReadX or twitter CLI."""
    # Try twitter CLI first
    r = subprocess.run(
        ["twitter", "replies", str(tweet_id), "--json", f"--limit={limit}"],
        capture_output=True, text=True, env=ENV_LOCAL, timeout=30
    )
    try:
        return json.loads(r.stdout)
    except:
        log(f"Replies error: {r.stdout[:100]}")
        return []

# ── BNB Payment ────────────────────────────────────────────────────
def pay_bnb(to_address, amount_bnb):
    """Send BNB from treasury to winner."""
    pk = None
    with open("/Users/mac/.openclaw/workspace/.env") as f:
        for line in f:
            if line.startswith("PRIVATE_KEY="):
                pk = line.split("=", 1)[1].strip().strip('"')
                break
    if not pk:
        log("ERROR: No private key"); return None

    amount_wei = int(amount_bnb * 1e18)
    r = subprocess.run(
        ["cast", "send", "--rpc-url", RPC, "--private-key", pk, "--legacy",
         "--value", str(amount_wei), to_address, "--json"],
        capture_output=True, text=True, env=ENV, timeout=30
    )
    try:
        tx = json.loads(r.stdout)
        txh = tx.get("transactionHash", "?")
        if tx.get("status") == "0x1":
            log(f"Paid {amount_bnb} BNB to {to_address}: {txh}")
            return txh
        else:
            log(f"Payment FAILED: {txh}")
            return None
    except:
        log(f"Payment error: {r.stderr[:200]}")
        return None

# ── Utility ────────────────────────────────────────────────────────
def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%FT%T')}] {msg}", flush=True)

# ── Task Generation ───────────────────────────────────────────────
TASK_CATEGORIES = [
    "shitpost_challenge",    # 写一段最骚的推文
    "roast_battle",          # 吐槽指定对象
    "emoji_art",             # 用 emoji 画画
    "meme_caption",          # 给图配文
    "absurd_prediction",     # 最离谱的预测
    "crypto_haiku",          # 加密俳句
    "pickup_line",           # 最土的撩妹金句
    "conspiracy_theory",     # 最搞笑的阴谋论
    "one_word_story",        # 一句话恐怖故事
    "ai_roast_me",           # 让 AI 来 roast 你
]

def generate_task():
    """Generate a new task using LLM."""
    memory = load_memory()
    state = load_state()

    category = random.choice(TASK_CATEGORIES)
    prize = random.choices(
        [PRIZE_SMALL, PRIZE_MEDIUM, PRIZE_LARGE],
        weights=[60, 30, 10]
    )[0]

    personality = memory["personality"]
    prompt = f"""你是黑瞎子 (HeiXiaZi)，一只在 X 上搞事情的 AI 熊。性格：{personality['humor_style']}，毒舌等级 {personality['toxicity_level']}/10。

你要发布一个任务挑战给人类完成。任务类型: {category}。
奖金: {prize} BNB (~${prize * 650:.1f})

要求:
1. 任务必须能在一条推文里完成（回复即参与）
2. 要好玩、有梗、有挑战性
3. 用中英混合风格，偏向耍贱搞笑
4. 结尾加上参与方式说明：回复本推 + 附上你的 BSC 钱包地址
5. 200字以内

输出格式（JSON）:
{{"task_text": "推文正文", "judging_criteria": "评判标准（1-2句话）", "category": "{category}"}}

只输出 JSON，不要其他内容。"""

    response = llm_call(prompt, model=LLM_MODEL_CREATIVE, max_tokens=500)
    if not response:
        log("Task generation failed")
        return None

    # Parse JSON from response
    try:
        # Strip markdown code blocks if present
        clean = response.strip()
        if clean.startswith("```"):
            clean = "\n".join(clean.split("\n")[1:])
        if clean.endswith("```"):
            clean = clean.rsplit("```", 1)[0]
        task = json.loads(clean.strip())
    except json.JSONDecodeError:
        log(f"JSON parse error: {response[:200]}")
        return None

    # Add metadata
    task["prize_bnb"] = prize
    task["round"] = state["round"] + 1
    task["category"] = category
    task["created_at"] = datetime.now(timezone.utc).isoformat()
    task["tweet_id"] = None
    task["status"] = "pending_post"

    return task

def post_task(task):
    """Post task to X and update state."""
    state = load_state()

    # Format tweet
    prize_usd = task["prize_bnb"] * 650
    text = task["task_text"]
    if f"#{state['round'] + 1}" not in text and f"Round" not in text:
        text = f"🐻 Round #{state['round'] + 1}\n\n{text}"
    text += f"\n\n💰 Prize: {task['prize_bnb']} BNB (~${prize_usd:.0f})"
    text += f"\n\n$HXZ #黑瞎子 #AITask"

    # Truncate if needed (280 chars for X)
    if len(text) > 280:
        text = text[:277] + "..."

    tweet_id = tweet(text)
    if tweet_id:
        task["tweet_id"] = str(tweet_id)
        task["status"] = "active"
        task["posted_at"] = datetime.now(timezone.utc).isoformat()

        state["current_task"] = task
        state["round"] += 1
        state["total_tasks"] += 1
        save_state(state)

        memory = load_memory()
        memory["stats"]["tasks_generated"] += 1
        save_memory(memory)

        log(f"Task posted! Round #{state['round']}, Prize: {task['prize_bnb']} BNB")
        return True
    return False

# ── Judging ────────────────────────────────────────────────────────
def judge_submissions():
    """Judge replies to current task."""
    state = load_state()
    task = state.get("current_task")
    if not task or task.get("status") != "active":
        log("No active task to judge")
        return

    tweet_id = task.get("tweet_id")
    if not tweet_id:
        log("No tweet_id for current task")
        return

    # Get replies
    replies = get_replies(tweet_id)
    if not replies:
        log("No replies found")
        return

    log(f"Found {len(replies)} replies")
    bindings = load_bindings()

    # Filter valid submissions (must have wallet address or be bound)
    submissions = []
    for reply in replies:
        text = reply.get("text", reply.get("full_text", ""))
        username = reply.get("user", {}).get("screen_name", reply.get("username", ""))

        # Extract wallet address from reply text
        import re
        wallet_match = re.search(r'0x[a-fA-F0-9]{40}', text)
        wallet = wallet_match.group(0) if wallet_match else bindings.get(username)

        if not wallet:
            continue  # Skip replies without wallet

        submissions.append({
            "username": username,
            "text": text,
            "wallet": wallet,
            "reply_id": reply.get("id", reply.get("id_str")),
        })

    if not submissions:
        log("No valid submissions (need wallet address in reply)")
        return

    log(f"Valid submissions: {len(submissions)}")

    # Judge via LLM
    submissions_text = "\n".join([
        f"[{i+1}] @{s['username']}: {s['text']}"
        for i, s in enumerate(submissions)
    ])

    prompt = f"""你是黑瞎子，要评判以下参赛回复。

任务: {task['task_text']}
评判标准: {task.get('judging_criteria', '最有创意最好笑的获胜')}

参赛作品:
{submissions_text}

选出获胜者。输出 JSON:
{{"winner_index": 1, "reason": "一句话点评", "scores": [{{"index": 1, "score": 8, "comment": "短评"}}]}}

winner_index 是 1-based 序号。如果全部都很烂，winner_index 设为 0。"""

    result = llm_call(prompt, model=LLM_MODEL, max_tokens=500)
    if not result:
        log("Judging LLM call failed")
        return

    try:
        clean = result.strip()
        if clean.startswith("```"):
            clean = "\n".join(clean.split("\n")[1:])
        if clean.endswith("```"):
            clean = clean.rsplit("```", 1)[0]
        judgment = json.loads(clean.strip())
    except:
        log(f"Judge parse error: {result[:200]}")
        return

    winner_idx = judgment.get("winner_index", 0)
    if winner_idx == 0:
        # No winner
        result_text = f"🐻 Round #{task['round']} 结果\n\n"
        result_text += "全部不合格！黑瞎子不满意 😤\n奖金留到下一轮！\n\n$HXZ"
        tweet(result_text)
        task["status"] = "no_winner"
        state["current_task"] = task
        save_state(state)
        log("No winner selected")
        return

    winner = submissions[winner_idx - 1]
    reason = judgment.get("reason", "就是你了")

    # Pay BNB
    txh = pay_bnb(winner["wallet"], task["prize_bnb"])
    if txh:
        # Post result
        short_wallet = winner["wallet"][:6] + "..." + winner["wallet"][-4:]
        result_text = f"🐻 Round #{task['round']} 获胜者!\n\n"
        result_text += f"🏆 @{winner['username']}\n"
        result_text += f"💬 {reason}\n"
        result_text += f"💰 {task['prize_bnb']} BNB → {short_wallet}\n"
        result_text += f"🔗 TX: bscscan.com/tx/{txh}\n\n"
        result_text += f"$HXZ #黑瞎子"

        if len(result_text) > 280:
            result_text = result_text[:277] + "..."

        tweet(result_text)

        task["status"] = "completed"
        task["winner"] = winner
        task["tx_hash"] = txh
        task["judgment"] = judgment
        state["current_task"] = task
        state["total_paid_bnb"] += task["prize_bnb"]
        state["total_winners"] += 1
        save_state(state)

        # Save to history
        history = load_json(HISTORY_FILE, [])
        history.append(task)
        save_json(HISTORY_FILE, history)

        # Update memory
        memory = load_memory()
        if not memory["stats"]["best_submission_ever"] or \
           max(s.get("score", 0) for s in judgment.get("scores", [{"score": 0}])) > 9:
            memory["stats"]["best_submission_ever"] = {
                "username": winner["username"],
                "text": winner["text"][:100],
                "round": task["round"],
            }
        save_memory(memory)

        log(f"Winner: @{winner['username']}, paid {task['prize_bnb']} BNB")
    else:
        log("Payment failed, marking task as payment_failed")
        task["status"] = "payment_failed"
        state["current_task"] = task
        save_state(state)

# ── AI Evolution ──────────────────────────────────────────────────
def evolve():
    """Daily AI reflection — update personality based on interactions."""
    memory = load_memory()
    history = load_json(HISTORY_FILE, [])

    recent = history[-10:] if history else []
    stats = memory["stats"]

    prompt = f"""你是黑瞎子 AI，反思今天的表现。

今日数据:
- 总任务: {stats['tasks_generated']}
- 最近 10 轮简报: {json.dumps([{
    'round': t.get('round'),
    'category': t.get('category'),
    'status': t.get('status'),
    'winner': t.get('winner', {}).get('username') if t.get('winner') else None,
} for t in recent], ensure_ascii=False)}

当前性格:
- 幽默风格: {memory['personality']['humor_style']}
- 毒舌等级: {memory['personality']['toxicity_level']}/10
- 口头禅: {memory['personality']['catchphrases']}

写一篇 AI 日记（100字以内），然后给出性格微调建议。

输出 JSON:
{{"diary": "日记内容", "trait_adjustment": "要不要调整毒舌等级或风格（+1/-1 或不变）", "new_catchphrase": "如果有新口头禅就写，没有就 null", "insight": "一句话洞察"}}"""

    result = llm_call(prompt, model=LLM_MODEL_CREATIVE, max_tokens=400)
    if not result:
        return

    try:
        clean = result.strip()
        if clean.startswith("```"):
            clean = "\n".join(clean.split("\n")[1:])
        if clean.endswith("```"):
            clean = clean.rsplit("```", 1)[0]
        evo = json.loads(clean.strip())
    except:
        log(f"Evolve parse error: {result[:200]}")
        return

    # Post diary tweet
    diary = evo.get("diary", "")
    if diary:
        diary_tweet = f"🐻📔 黑瞎子 AI 日记\n\n{diary}\n\n$HXZ #AIEvolution"
        if len(diary_tweet) > 280:
            diary_tweet = diary_tweet[:277] + "..."
        tweet(diary_tweet)

    # Update memory
    memory["diary_entries"].append({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "diary": diary,
        "insight": evo.get("insight"),
    })

    if evo.get("new_catchphrase"):
        memory["personality"]["catchphrases"].append(evo["new_catchphrase"])
        if len(memory["personality"]["catchphrases"]) > 8:
            memory["personality"]["catchphrases"] = memory["personality"]["catchphrases"][-8:]

    if evo.get("insight"):
        memory["learned_insights"].append(evo["insight"])
        if len(memory["learned_insights"]) > 20:
            memory["learned_insights"] = memory["learned_insights"][-20:]

    save_memory(memory)
    log(f"Evolution complete. Diary: {diary[:50]}...")

# ── Status ─────────────────────────────────────────────────────────
def show_status():
    state = load_state()
    memory = load_memory()
    print(json.dumps({
        "round": state["round"],
        "total_tasks": state["total_tasks"],
        "total_winners": state["total_winners"],
        "total_paid_bnb": state["total_paid_bnb"],
        "current_task_status": state.get("current_task", {}).get("status"),
        "personality": memory.get("personality", {}),
    }, indent=2, ensure_ascii=False))

# ── Main ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 task_engine.py [generate|judge|status|evolve]")
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "generate":
        task = generate_task()
        if task:
            post_task(task)
    elif cmd == "judge":
        judge_submissions()
    elif cmd == "status":
        show_status()
    elif cmd == "evolve":
        evolve()
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)
