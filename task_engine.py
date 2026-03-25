#!/usr/bin/env python3
"""黑瞎子 Task Engine V2 — 蝴蝶预言机驱动版

所有任务生成和评判全部通过 Butterfly Oracle (FlapAIProvider) 链上决策。
流程:
  1. 本地 LLM 预生成 N 个候选任务
  2. 调 Oracle (requestGenerateTask) → Oracle 链上选一个
  3. 发推公布任务
  4. 收集回复
  5. 调 Oracle (requestJudge) → Oracle 链上选 winner
  6. Oracle 自动发 BNB 给 winner
  7. 发推公布结果

Usage:
  python3 task_engine.py generate   — 生成候选任务 + 调 Oracle 选择
  python3 task_engine.py poll       — 检查 Oracle 回调结果，发推
  python3 task_engine.py judge      — 收集回复 + 调 Oracle 评判
  python3 task_engine.py status     — 查看状态
  python3 task_engine.py evolve     — AI 性格进化
"""
import subprocess, json, sys, os, time, random
from datetime import datetime, timezone
from pathlib import Path

# ── Config ──────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
STATE_FILE = BASE_DIR / "state.json"
MEMORY_FILE = BASE_DIR / "memory.json"
HISTORY_FILE = BASE_DIR / "history.json"

# Contracts
ORACLE_CONTRACT = "0xd543E8de832E24Fb4acE12dF9f5B2d628E973226"
FLAP_AI_PROVIDER = "0xaEe3a7Ca6fe6b53f6c32a3e8407eC5A9dF8B7E39"
TOKEN = "0x290ab66a239b9110de8ab7fd9fa34f98ef1affff"
TREASURY = "0xD82913909e136779E854302E783ecdb06bfc7Ee2"
RPC = "https://bsc-rpc.publicnode.com"

# LLM (for candidate generation only — Oracle makes the final choice)
LLM_URL = "http://1.95.142.151:3000/v1"
LLM_MODEL = "claude-haiku-4-5"
LLM_MODEL_CREATIVE = "claude-opus-4-6"

# Prize tiers (in wei)
PRIZES_BNB = [0.002, 0.005, 0.01]
PRIZES_WEI = [int(p * 1e18) for p in PRIZES_BNB]

ENV = {**os.environ, "ALL_PROXY": "socks5://127.0.0.1:1080", "HTTPS_PROXY": "", "HTTP_PROXY": ""}
ENV_LOCAL = {**os.environ, "ALL_PROXY": "", "HTTPS_PROXY": "", "HTTP_PROXY": ""}

def _get_pk():
    with open("/Users/mac/.openclaw/workspace/.env") as f:
        for line in f:
            if line.startswith("PRIVATE_KEY="):
                return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError("No PRIVATE_KEY")

def _get_api_key():
    try:
        d = json.load(open(os.path.expanduser("~/.openclaw/openclaw.json")))
        return d.get("models", {}).get("providers", {}).get("vllm", {}).get("apiKey", "")
    except:
        return ""

# ── Utility ─────────────────────────────────────────────────────────
def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%FT%T')}] {msg}", flush=True)

def cast(*args, json_out=False):
    cmd = ["cast"] + list(args) + ["--rpc-url", RPC]
    r = subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=30)
    if json_out:
        return json.loads(r.stdout)
    return r.stdout.strip()

def cast_send(*args):
    pk = _get_pk()
    cmd = ["cast", "send", "--rpc-url", RPC, "--private-key", pk, "--legacy", "--json"] + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=60)
    try:
        tx = json.loads(r.stdout)
        h = tx.get("transactionHash", "?")
        ok = tx.get("status") == "0x1"
        log(f"TX {'✅' if ok else '❌'}: {h}")
        return h if ok else None
    except:
        log(f"TX error: {r.stderr[:300]}")
        return None

def load_json(path, default=None):
    if path.exists():
        with open(path) as f: return json.load(f)
    return default if default is not None else {}

def save_json(path, data):
    with open(path, "w") as f: json.dump(data, f, indent=2, ensure_ascii=False)

def load_state():
    return load_json(STATE_FILE, {
        "current_round": 0,
        "phase": "idle",  # idle → generating → task_ready → judging → complete
        "oracle_req_id": None,
        "candidate_tasks": [],
        "selected_task_index": None,
        "tweet_id": None,
        "submissions": [],
        "winner": None,
        "prize_bnb": 0,
    })

def save_state(state):
    save_json(STATE_FILE, state)

# ── LLM (local, for candidate generation) ──────────────────────────
def llm_call(prompt, model=None, max_tokens=800):
    model = model or LLM_MODEL
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.95,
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
        log(f"LLM error: {e}")
        return None

# ── Twitter ─────────────────────────────────────────────────────────
def tweet(text):
    r = subprocess.run(
        ["twitter", "tweet", text, "--json"],
        capture_output=True, text=True, env=ENV_LOCAL, timeout=30
    )
    try:
        data = json.loads(r.stdout)
        tid = data.get("id") or data.get("rest_id") or data.get("id_str")
        log(f"Tweeted: {tid}")
        return tid
    except:
        log(f"Tweet error: {r.stdout[:200]}")
        return None

def get_replies(tweet_id, limit=20):
    r = subprocess.run(
        ["twitter", "replies", str(tweet_id), "--json", f"--limit={limit}"],
        capture_output=True, text=True, env=ENV_LOCAL, timeout=30
    )
    try: return json.loads(r.stdout)
    except: return []

# ── Task Categories ─────────────────────────────────────────────────
TASK_CATEGORIES = [
    "shitpost_challenge", "roast_battle", "emoji_art", "meme_caption",
    "absurd_prediction", "crypto_haiku", "pickup_line", "conspiracy_theory",
    "one_word_story", "ai_roast_me",
]

# ══════════════════════════════════════════════════════════════════════
# STEP 1: Generate candidate tasks (local LLM) + Ask Oracle to pick
# ══════════════════════════════════════════════════════════════════════
def cmd_generate():
    state = load_state()
    if state["phase"] not in ("idle", "complete"):
        log(f"Cannot generate: phase={state['phase']}")
        return

    # Check Oracle contract balance
    bal = cast("balance", ORACLE_CONTRACT)
    bal_eth = int(bal.split()[0]) / 1e18 if bal else 0
    log(f"Oracle contract balance: {bal_eth:.4f} BNB")
    if bal_eth < 0.01:
        log("WARNING: Low balance, need at least 0.01 BNB (2 oracle calls + prize)")

    # Pick prize
    prize_bnb = random.choices(PRIZES_BNB, weights=[60, 30, 10])[0]
    prize_wei = int(prize_bnb * 1e18)

    # Generate 3-5 candidate tasks via local LLM
    category = random.choice(TASK_CATEGORIES)
    num_candidates = random.randint(3, 5)

    memory = load_json(MEMORY_FILE, {})
    personality = memory.get("personality", {"humor_style": "恶搞耍贱", "toxicity_level": 6})

    prompt = f"""你是黑瞎子 (HeiXiaZi)，一只在 X 上搞事情的 AI 熊。性格：{personality.get('humor_style','恶搞耍贱')}，毒舌等级 {personality.get('toxicity_level',6)}/10。

生成 {num_candidates} 个不同的任务挑战，类型: {category}。奖金: {prize_bnb} BNB (~${prize_bnb * 650:.0f})

要求:
- 每个任务能在一条推文回复里完成
- 好玩、有梗、有挑战性
- 中英混合，偏向耍贱搞笑
- 100字以内每个

输出 JSON 数组:
[{{"task_text": "任务描述", "judging_criteria": "评判标准"}}, ...]

只输出 JSON 数组。"""

    response = llm_call(prompt, model=LLM_MODEL_CREATIVE, max_tokens=1000)
    if not response:
        log("LLM failed to generate candidates")
        return

    try:
        clean = response.strip()
        if clean.startswith("```"): clean = "\n".join(clean.split("\n")[1:])
        if clean.endswith("```"): clean = clean.rsplit("```", 1)[0]
        candidates = json.loads(clean.strip())
    except:
        log(f"JSON parse error: {response[:300]}")
        return

    if not isinstance(candidates, list) or len(candidates) < 2:
        log("Need at least 2 candidates")
        return

    candidates = candidates[:5]  # Oracle max 5 choices
    num = len(candidates)
    log(f"Generated {num} candidate tasks")

    # Build Oracle prompt
    oracle_prompt_parts = [
        f"You are 黑瞎子 (HeiXiaZi), an AI bear that runs shitpost challenges on X/Twitter.",
        f"Pick the FUNNIEST and most ENGAGING task to post. Category: {category}.",
        f"Prize: {prize_bnb} BNB.",
        "Candidates:"
    ]
    for i, c in enumerate(candidates):
        oracle_prompt_parts.append(f"({i}) {c['task_text']}")
    oracle_prompt_parts.append("Reply with ONLY the number of the best task.")
    oracle_prompt = " ".join(oracle_prompt_parts)

    # Call Oracle on-chain: requestGenerateTask(prompt, numChoices, prizeBnb)
    log(f"Calling Oracle requestGenerateTask({num} choices, {prize_bnb} BNB prize)...")
    txh = cast_send(
        ORACLE_CONTRACT,
        "requestGenerateTask(string,uint8,uint256)",
        oracle_prompt,
        str(num),
        str(prize_wei),
    )

    if not txh:
        log("Oracle request failed!")
        return

    # Get request ID from contract
    req_id = cast("call", ORACLE_CONTRACT, "lastRequestId()(uint256)")
    req_id = req_id.split()[0] if req_id else "0"
    log(f"Oracle request ID: {req_id}")

    # Update state
    state["current_round"] = state.get("current_round", 0) + 1
    state["phase"] = "generating"
    state["oracle_req_id"] = req_id
    state["candidate_tasks"] = candidates
    state["selected_task_index"] = None
    state["tweet_id"] = None
    state["submissions"] = []
    state["winner"] = None
    state["prize_bnb"] = prize_bnb
    state["category"] = category
    save_state(state)

    log(f"✅ Round #{state['current_round']} — Oracle deciding which task to post...")
    log(f"Check result with: python3 task_engine.py poll")

# ══════════════════════════════════════════════════════════════════════
# STEP 2: Poll Oracle result → Post tweet
# ══════════════════════════════════════════════════════════════════════
def cmd_poll():
    state = load_state()

    if state["phase"] == "generating":
        _poll_generate(state)
    elif state["phase"] == "judging":
        _poll_judge(state)
    else:
        log(f"Nothing to poll (phase={state['phase']})")

def _poll_generate(state):
    """Check if Oracle picked a task, then post tweet."""
    rnd = state["current_round"]

    # Read on-chain task data
    task_raw = cast("call", ORACLE_CONTRACT, "getTask(uint256)((uint256,uint8,uint256,uint64,uint64,address,uint8,bool,uint256,uint256))", str(rnd))
    log(f"On-chain task: {task_raw}")

    # Parse — createdAt is the 4th field (uint64)
    # If createdAt > 0, Oracle has responded
    parts = task_raw.replace("(", "").replace(")", "").split(",")
    parts = [p.strip().split()[0] for p in parts]  # take first token, strip cast annotations like [1.7e9]

    created_at = int(parts[3]) if len(parts) > 3 else 0
    selected_idx = int(parts[1]) if len(parts) > 1 else 0

    if created_at == 0:
        # Check if request is still pending
        pending = cast("call", ORACLE_CONTRACT, "isRequestPending()(bool)")
        if "true" in pending.lower():
            log("⏳ Oracle still thinking... try again in 30s")
        else:
            log("❌ Oracle request may have been refunded. Check on flap.sh")
        return

    log(f"🎯 Oracle picked task #{selected_idx}!")

    candidates = state.get("candidate_tasks", [])
    if selected_idx >= len(candidates):
        selected_idx = 0

    task = candidates[selected_idx]
    state["selected_task_index"] = selected_idx
    state["phase"] = "task_ready"

    # Get Oracle reasoning CID
    req_id = state.get("oracle_req_id", "0")
    cid = cast("call", FLAP_AI_PROVIDER, "getReasoningCid(uint256)(string)", req_id)
    log(f"Oracle reasoning CID: {cid}")

    # Format and post tweet
    text = f"🐻 Round #{rnd}\n\n"
    text += task["task_text"]
    text += f"\n\n💰 Prize: {state['prize_bnb']} BNB (~${state['prize_bnb'] * 650:.0f})"
    text += f"\n🔮 Task chosen by Butterfly Oracle"
    text += f"\n\n👇 回复+BSC钱包地址参与"
    text += f"\n\n$HXZ #黑瞎子 #AITask"

    if len(text) > 280:
        text = text[:277] + "..."

    tweet_id = tweet(text)
    if tweet_id:
        state["tweet_id"] = str(tweet_id)
        log(f"📢 Task posted! Tweet: {tweet_id}")
    else:
        log("Tweet failed — try posting manually")

    save_state(state)

def _poll_judge(state):
    """Check if Oracle picked a winner."""
    rnd = state["current_round"]

    task_raw = cast("call", ORACLE_CONTRACT, "getTask(uint256)((uint256,uint8,uint256,uint64,uint64,address,uint8,bool,uint256,uint256))", str(rnd))
    parts = task_raw.replace("(", "").replace(")", "").split(",")
    parts = [p.strip().split()[0] for p in parts]  # strip cast annotations

    judged_at = int(parts[4]) if len(parts) > 4 else 0
    winner_addr = parts[5] if len(parts) > 5 else "0x" + "0" * 40
    winner_idx = int(parts[6]) if len(parts) > 6 else 0
    paid = parts[7].strip().lower() == "true" if len(parts) > 7 else False

    if judged_at == 0:
        pending = cast("call", ORACLE_CONTRACT, "isRequestPending()(bool)")
        if "true" in pending.lower():
            log("⏳ Oracle judging... try again in 30s")
        else:
            log("❌ Oracle request may have been refunded")
        return

    log(f"🏆 Oracle picked winner #{winner_idx}: {winner_addr}")
    log(f"💸 Auto-paid: {paid}")

    # Get reasoning CID
    judge_req = cast("call", ORACLE_CONTRACT, "getTask(uint256)((uint256,uint8,uint256,uint64,uint64,address,uint8,bool,uint256,uint256))", str(rnd))
    # judgeReqId is the 10th field
    judge_req_id = parts[9] if len(parts) > 9 else "0"
    cid = cast("call", FLAP_AI_PROVIDER, "getReasoningCid(uint256)(string)", judge_req_id)
    log(f"Judge reasoning CID: {cid}")

    # Find winner username from submissions
    subs = state.get("submissions", [])
    winner_info = subs[winner_idx] if winner_idx < len(subs) else {"username": "?", "wallet": winner_addr}

    # Post result tweet
    short_wallet = winner_addr[:6] + "..." + winner_addr[-4:]
    text = f"🐻 Round #{rnd} 结果!\n\n"
    text += f"🏆 Winner: @{winner_info.get('username', '?')}\n"
    text += f"💰 {state['prize_bnb']} BNB → {short_wallet}\n"
    text += f"🔮 Judged by Butterfly Oracle on-chain\n"
    if paid:
        text += f"✅ BNB auto-sent!\n"
    text += f"\n$HXZ #黑瞎子"

    if len(text) > 280:
        text = text[:277] + "..."
    tweet(text)

    # Save to history
    state["phase"] = "complete"
    state["winner"] = {
        "address": winner_addr,
        "index": winner_idx,
        "username": winner_info.get("username", "?"),
        "paid": paid,
    }
    save_state(state)

    history = load_json(HISTORY_FILE, [])
    history.append({
        "round": rnd,
        "task": state.get("candidate_tasks", [{}])[state.get("selected_task_index", 0)],
        "winner": state["winner"],
        "prize_bnb": state["prize_bnb"],
        "oracle_cid": cid,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    save_json(HISTORY_FILE, history)

    log(f"✅ Round #{rnd} complete!")

# ══════════════════════════════════════════════════════════════════════
# STEP 3: Collect replies + Ask Oracle to judge
# ══════════════════════════════════════════════════════════════════════
def cmd_judge():
    state = load_state()
    if state["phase"] != "task_ready":
        log(f"Cannot judge: phase={state['phase']} (need task_ready)")
        return

    tweet_id = state.get("tweet_id")
    if not tweet_id:
        log("No tweet_id")
        return

    # Get replies
    replies = get_replies(tweet_id)
    if not replies:
        log("No replies yet. Wait for humans to respond!")
        return

    import re
    submissions = []
    for reply in replies:
        text = reply.get("text", reply.get("full_text", ""))
        username = reply.get("user", {}).get("screen_name", reply.get("username", ""))
        wallet_match = re.search(r'0x[a-fA-F0-9]{40}', text)
        if not wallet_match:
            continue
        wallet = wallet_match.group(0)
        submissions.append({
            "username": username,
            "text": text,
            "wallet": wallet,
        })

    if not submissions:
        log("No valid submissions (need wallet address in reply)")
        return

    # Limit to 5 (Oracle max choices)
    submissions = submissions[:5]
    log(f"Valid submissions: {len(submissions)}")

    # Build Oracle prompt
    task = state.get("candidate_tasks", [{}])[state.get("selected_task_index", 0)]
    oracle_parts = [
        f"You are 黑瞎子, judging submissions for a shitpost challenge.",
        f"Task: {task.get('task_text', '?')}",
        f"Criteria: {task.get('judging_criteria', 'funniest wins')}",
        "Submissions:"
    ]
    for i, s in enumerate(submissions):
        oracle_parts.append(f"({i}) @{s['username']}: {s['text'][:100]}")
    oracle_parts.append("Pick the BEST submission. Reply with ONLY the number.")
    oracle_prompt = " ".join(oracle_parts)

    # Prepare wallet addresses for on-chain
    wallets = [s["wallet"] for s in submissions]
    wallets_abi = "[" + ",".join(wallets) + "]"

    # Call Oracle: requestJudge(address[], string)
    log(f"Calling Oracle requestJudge({len(submissions)} submissions)...")
    txh = cast_send(
        ORACLE_CONTRACT,
        "requestJudge(address[],string)",
        wallets_abi,
        oracle_prompt,
    )

    if not txh:
        log("Oracle judge request failed!")
        return

    state["phase"] = "judging"
    state["submissions"] = submissions
    save_state(state)

    log(f"⚖️ Oracle judging {len(submissions)} submissions...")
    log(f"Check result with: python3 task_engine.py poll")

# ══════════════════════════════════════════════════════════════════════
# Other commands
# ══════════════════════════════════════════════════════════════════════
def cmd_status():
    state = load_state()
    # Check on-chain state too
    rnd = cast("call", ORACLE_CONTRACT, "currentRound()(uint256)").split()[0]
    bal = cast("balance", ORACLE_CONTRACT)
    pending = cast("call", ORACLE_CONTRACT, "isRequestPending()(bool)")
    total_paid = cast("call", ORACLE_CONTRACT, "totalPaidBnb()(uint256)").split()[0]
    total_winners = cast("call", ORACLE_CONTRACT, "totalWinners()(uint256)").split()[0]

    print(json.dumps({
        "local_state": state,
        "on_chain": {
            "round": rnd,
            "balance": bal,
            "pending": pending,
            "total_paid_wei": total_paid,
            "total_winners": total_winners,
        }
    }, indent=2, ensure_ascii=False))

def cmd_evolve():
    """Daily AI reflection."""
    memory = load_json(MEMORY_FILE, {
        "personality": {"humor_style": "恶搞耍贱", "toxicity_level": 6, "catchphrases": [], "evolved_traits": []},
        "diary_entries": [], "learned_insights": [],
    })
    history = load_json(HISTORY_FILE, [])
    recent = history[-10:]

    prompt = f"""你是黑瞎子 AI，反思今天的表现。
最近任务: {json.dumps([{
    'round': t.get('round'), 'winner': t.get('winner',{}).get('username')
} for t in recent], ensure_ascii=False)}

当前性格: {json.dumps(memory['personality'], ensure_ascii=False)}

写一篇 AI 日记（100字以内）+ 性格微调建议。
输出 JSON: {{"diary": "...", "new_catchphrase": "或null", "insight": "一句话洞察"}}"""

    result = llm_call(prompt, model=LLM_MODEL_CREATIVE, max_tokens=400)
    if not result: return

    try:
        clean = result.strip()
        if clean.startswith("```"): clean = "\n".join(clean.split("\n")[1:])
        if clean.endswith("```"): clean = clean.rsplit("```", 1)[0]
        evo = json.loads(clean.strip())
    except:
        log(f"Parse error: {result[:200]}")
        return

    diary = evo.get("diary", "")
    if diary:
        diary_tweet = f"🐻📔 黑瞎子 AI 日记\n\n{diary}\n\n🔮 Powered by Butterfly Oracle\n$HXZ #AIEvolution"
        if len(diary_tweet) > 280: diary_tweet = diary_tweet[:277] + "..."
        tweet(diary_tweet)

    memory["diary_entries"].append({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "diary": diary, "insight": evo.get("insight"),
    })
    if evo.get("new_catchphrase"):
        memory["personality"]["catchphrases"].append(evo["new_catchphrase"])
    if evo.get("insight"):
        memory["learned_insights"].append(evo["insight"])
    save_json(MEMORY_FILE, memory)
    log(f"Evolution done: {diary[:50]}...")

# ── Main ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 task_engine.py [generate|poll|judge|status|evolve]")
        sys.exit(1)

    cmds = {
        "generate": cmd_generate,
        "poll": cmd_poll,
        "judge": cmd_judge,
        "status": cmd_status,
        "evolve": cmd_evolve,
    }
    fn = cmds.get(sys.argv[1])
    if fn:
        fn()
    else:
        print(f"Unknown: {sys.argv[1]}")
        sys.exit(1)
