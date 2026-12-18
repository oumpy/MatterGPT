#!/usr/bin/env python3

# MatterGPT (mattergpt.py) version 1.2.5
# Originally written entirely by ChatGPT (ChatGPT-4o based)
# Development continues with AI, including Claude
# @2023-2026 AtamaokaC
# Python Party of Osaka University Medical School, Japan
# License: GNU General Public License v3

import re
import os
import hmac
import sys
import time
import subprocess
import argparse
import logging
import io
import requests
from dotenv import load_dotenv
from flask import Flask, request, jsonify, g
try:
    # mattermostautodriver >= 10.x (11.x has only TypedDriver)
    from mattermostautodriver import TypedDriver as MMDriver
    MM_TYPED_DRIVER = True
except ImportError:
    # mattermostautodriver <= 2.x has only the untyped Driver
    from mattermostautodriver import Driver as MMDriver
    MM_TYPED_DRIVER = False
import openai
from openai import OpenAI, OpenAIError, BadRequestError
from openai import OpenAIError, APIError, RateLimitError, APITimeoutError, InternalServerError, AuthenticationError

# ========================
# Argument parsing section
# ========================
def env_float(name):
    """Float value of an environment variable, or None if it is unset or empty."""
    value = os.environ.get(name)
    return float(value) if value not in (None, '') else None

def parse_args():
    parser = argparse.ArgumentParser(description="MatterGPT: ChatGPT-powered Mattermost bot")

    # Mattermost and Webhook configuration
    parser.add_argument('--mm-url', default=os.environ.get('MATTERGPT_MM_URL', 'localhost'),
                        help='Mattermost server URL')
    parser.add_argument('--mm-port', type=int, default=os.environ.get('MATTERGPT_MM_PORT', 443),
                        help='Mattermost server port')
    parser.add_argument('--mm-scheme', default=os.environ.get('MATTERGPT_MM_SCHEME', 'https'),
                        help='Mattermost server scheme (http or https)')
    parser.add_argument('--webhook-host', default=os.environ.get('MATTERGPT_WEBHOOK_HOST', '0.0.0.0'),
                        help='Webhook listening host')
    parser.add_argument('--webhook-port', type=int, default=os.environ.get('MATTERGPT_WEBHOOK_PORT', 5000),
                        help='Webhook listening port')

    # Authentication tokens
    parser.add_argument('--outgoing-webhook-token', default=os.environ.get('MATTERGPT_OUTGOING_WEBHOOK_TOKEN'),
                        help='Token for Mattermost outgoing webhook')
    parser.add_argument('--bot-token', default=os.environ.get('MATTERGPT_BOT_TOKEN'),
                        help='Bot token for Mattermost API')
    parser.add_argument('--openai-api-key', default=os.environ.get('MATTERGPT_OPENAI_API_KEY'),
                        help='OpenAI API key')

    # ChatGPT and prompt configuration
    parser.add_argument('--gpt-model', default=os.environ.get('MATTERGPT_GPT_MODEL', 'gpt-6-luna'),
                        help='OpenAI ChatGPT model')
    parser.add_argument('--system-message', default=os.environ.get('MATTERGPT_SYSTEM_MESSAGE',
                                                                    'You are ChatGPT, a large language model trained by OpenAI.'),
                        help='System message at beginning of conversation')
    parser.add_argument('--additional-message', default=os.environ.get('MATTERGPT_ADDITIONAL_MESSAGE', ''),
                        help='Additional user message to be appended')

    # Token and generation control
    # (sampling parameters are sent only when set; otherwise the model default applies)
    parser.add_argument('--max-tokens', type=int, default=int(os.environ.get('MATTERGPT_MAX_TOKENS', 1000)),
                        help='Maximum tokens for the generated text (including reasoning tokens)')
    parser.add_argument('--temperature', type=float, default=env_float('MATTERGPT_TEMPERATURE'),
                        help='Temperature for randomness in output')
    parser.add_argument('--top-p', type=float, default=env_float('MATTERGPT_TOP_P'),
                        help='Nucleus sampling value')
    parser.add_argument('--frequency-penalty', type=float, default=env_float('MATTERGPT_FREQUENCY_PENALTY'),
                        help='Frequency penalty for repeated words')
    parser.add_argument('--presence-penalty', type=float, default=env_float('MATTERGPT_PRESENCE_PENALTY'),
                        help='Penalty for introducing new topics')
    parser.add_argument('--reasoning-effort', default=os.environ.get('MATTERGPT_REASONING_EFFORT') or None,
                        help='Reasoning effort for reasoning models, e.g. none, low, medium, high (default: model default)')

    # Thread history controls
    parser.add_argument('--max-thread-posts', type=int, default=int(os.environ.get('MATTERGPT_MAX_THREAD_POSTS', 0)),
                        help='Maximum number of posts to fetch in a thread (0 = unlimited)')
    parser.add_argument('--max-thread-tokens', type=int, default=int(os.environ.get('MATTERGPT_MAX_THREAD_TOKENS', 4096)),
                        help='Maximum tokens allowed from thread history')

    # Logging and server configuration
    parser.add_argument('--logfile', default=os.environ.get('MATTERGPT_LOGFILE'),
                        help='Path to log file (default: stdout)')
    parser.add_argument('--loglevel', default=os.environ.get('MATTERGPT_LOGLEVEL', 'INFO'),
                        help='Logging level')
    parser.add_argument('--debug', action='store_true', default=os.environ.get('MATTERGPT_DEBUG', 'false').lower() == 'true',
                        help='Enable debug mode for Flask')
    parser.add_argument('--flush-logs', action='store_true', default=os.environ.get('MATTERGPT_FLUSH_LOGS', 'false').lower() == 'true',
                        help='Flush logs immediately')

    # Gunicorn
    parser.add_argument('--gunicorn-path', default=os.environ.get('MATTERGPT_GUNICORN_PATH'),
                        help='Path to Gunicorn executable')
    parser.add_argument('--workers', type=int, default=int(os.environ.get('MATTERGPT_WORKERS', 1)),
                        help='Number of Gunicorn worker processes')
    parser.add_argument('--timeout', type=int, default=int(os.environ.get('MATTERGPT_TIMEOUT', 30)),
                        help='Time limit for handling a request, in seconds (the Gunicorn worker timeout)')

    args = parser.parse_args()
    if not args.outgoing_webhook_token:
        # Without a token to compare with, every request would be accepted.
        parser.error('the outgoing webhook token is required '
                     '(--outgoing-webhook-token or MATTERGPT_OUTGOING_WEBHOOK_TOKEN)')
    return args

# ================
# Logging utilities
# ================
def open_logfile(path):
    # The log can contain tokens and message contents (especially at DEBUG),
    # so keep it readable by the owner only, regardless of the umask.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)  # also tighten a pre-existing file
    except OSError:
        pass  # not the owner; leave the existing mode as it is
    return os.fdopen(fd, 'a', encoding='utf-8', buffering=1)

def configure_logging(args):
    loglevel = getattr(logging, args.loglevel.upper(), logging.INFO)
    stream = open_logfile(args.logfile) if args.logfile else io.TextIOWrapper(
        sys.stdout.buffer, encoding='utf-8', write_through=args.flush_logs)
    logging.basicConfig(
        level=loglevel,
        stream=stream,
        format='[%(asctime)s] %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

# ===========
# Token count
# ===========
def tokenize(text):
    # A rough estimate: each ASCII word counts as one token and every other
    # character as one. Text written without spaces between words (Japanese,
    # Chinese, ...) would otherwise count as one token per sentence.
    return re.findall(r'\w+|\S', text, re.ASCII)

def estimate_token_count(text):
    return len(tokenize(text))

# ==========================
# OpenAI request parameters
# ==========================
# Optional parameters are sent only when they are set. Some models reject them
# even then (newer reasoning models accept only a subset of the sampling
# parameters): one that the configured model rejects is remembered here and
# left out of all later requests.
OPTIONAL_PARAMS = ('temperature', 'top_p', 'frequency_penalty', 'presence_penalty', 'reasoning_effort')
unsupported_params = set()

def build_completion_params(args, messages):
    params = {
        'model': args.gpt_model,
        'messages': messages,
        'max_completion_tokens': args.max_tokens,
        'temperature': args.temperature,
        'top_p': args.top_p,
        'frequency_penalty': args.frequency_penalty,
        'presence_penalty': args.presence_penalty,
    }
    if args.reasoning_effort:
        params['reasoning_effort'] = args.reasoning_effort
    return {k: v for k, v in params.items() if v is not None and k not in unsupported_params}

def rejected_optional_param(error):
    """Return the optional parameter a BadRequestError complains about, if any."""
    code = getattr(error, 'code', None)
    param = getattr(error, 'param', None)
    match = re.search(r"unsupported (?:parameter|value): '([\w.]+)'", str(error), re.IGNORECASE)
    if code not in ('unsupported_parameter', 'unsupported_value') and not match:
        return None
    if param not in OPTIONAL_PARAMS and match:
        param = match.group(1)
    return param if param in OPTIONAL_PARAMS else None

# ========
# Timeouts
# ========
MM_TIMEOUT = 30  # seconds, for one request to the Mattermost API

def openai_time_budget(args):
    """Seconds a webhook request may spend before OpenAI has answered.

    It is the request time limit less a reserve for posting the reply, so
    that a slow request ends in a notice in the thread rather than in the
    worker being killed. A short limit keeps at least half of it.
    """
    return max(args.timeout - MM_TIMEOUT - 10, args.timeout / 2)

# ==========
# Reply text
# ==========
def reply_text(content, finish_reason, args):
    """Text to post for a completion, noting when it is cut off or empty.

    The output limit covers reasoning tokens too, so a reasoning model can
    reach it in the middle of the text or before writing any of it.
    """
    content = content or ''
    if finish_reason == 'length':
        logging.warning(f"Output limit of {args.max_tokens} tokens reached.")
        if content.strip():
            return content + f"\n\n(MatterGPT: the reply was cut off at the output limit of {args.max_tokens} tokens.)"
        return (f"(MatterGPT: no reply, because the output limit of {args.max_tokens} tokens was used up "
                "before any text was written. A higher MATTERGPT_MAX_TOKENS may help.)")
    if not content.strip():
        logging.warning(f"Empty reply from the model (finish reason: {finish_reason}).")
        return f"(MatterGPT: the model returned no text; finish reason: {finish_reason}.)"
    return content

# ===============
# Error reporting
# ===============
def error_notice(error):
    """Message for the thread when no reply could be produced.

    It names the kind of error only: the error text can hold details that do
    not belong in a channel, and the log has it anyway.
    """
    details = [type(error).__name__]
    if isinstance(error, OpenAIError):
        source = 'the request to OpenAI failed'
        if getattr(error, 'status_code', None):
            details.append(f'HTTP {error.status_code}')
        if getattr(error, 'code', None):
            details.append(str(error.code))
    else:
        source = 'an internal error occurred'
    return f"(MatterGPT: no reply, because {source}: {', '.join(details)}. See the bot log for details.)"

# ========================
# Thread history retrieval
# ========================
def get_thread_history(post_id, max_posts, max_tokens, args):
    url = f"{args.mm_scheme}://{args.mm_url}:{args.mm_port}/api/v4/posts/{post_id}/thread"
    headers = {'Authorization': f'Bearer {args.bot_token}'}
    resp = requests.get(url, headers=headers, timeout=MM_TIMEOUT)
    resp.raise_for_status()

    posts = sorted(resp.json()["posts"].values(), key=lambda p: p["create_at"])
    history = []
    total = 0
    for post in reversed(posts):
        count = estimate_token_count(post["message"])
        if max_posts and len(history) >= max_posts:
            break
        if total + count > max_tokens:
            break
        history.append((post["user_id"], post["message"]))
        total += count
    return list(reversed(history))

# ========================
# Mattermost + Flask setup
# ========================
def init_mattermost_driver(args):
    driver = MMDriver({
        "url": args.mm_url,
        "port": args.mm_port,
        "scheme": args.mm_scheme,
        "token": args.bot_token
    })
    driver.login()
    return driver

def create_app(args, mm_driver, mm_bot_id):
    app = Flask(__name__)
    app.config['ARGS'] = args

    def post_message(channel_id, root_id, message):
        post = {
            'channel_id': channel_id,
            'message': message,
            'root_id': root_id,
        }
        if MM_TYPED_DRIVER:
            mm_driver.posts.create_post(**post)
        else:
            mm_driver.posts.create_post(post)

    def generate_reply(root_id, deadline):
        """Ask OpenAI for a reply to the thread and return its text.

        deadline is the time.monotonic() value by which OpenAI must have answered.
        """
        additional_tokens = estimate_token_count(args.additional_message)
        thread = get_thread_history(root_id, args.max_thread_posts,
                                    args.max_thread_tokens - args.max_tokens - additional_tokens, args)

        messages = [{"role": "system", "content": args.system_message}]
        for user_id, msg in thread:
            role = "assistant" if user_id == mm_bot_id else "user"
            messages.append({"role": role, "content": msg})
        if messages and args.additional_message:
            messages[-1]["content"] += "\n" + args.additional_message

        # Send the request to OpenAI, retrying on context_length_exceeded,
        # on optional parameters the model does not accept, and once on a
        # connection or server error. The retries are done here rather than
        # by the client, whose own retries could run past the deadline.
        client = OpenAI(api_key=args.openai_api_key, max_retries=0)
        transient_retries = 1
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("No time left for the OpenAI request.")
            try:
                response = client.chat.completions.create(**build_completion_params(args, messages),
                                                          timeout=remaining)
                break
            except openai.BadRequestError as e:
                rejected = rejected_optional_param(e)
                if rejected and rejected not in unsupported_params:
                    logging.warning(f"Model {args.gpt_model} does not accept '{rejected}'. Retrying without it.")
                    unsupported_params.add(rejected)
                # The error code is what identifies this case: newer openai
                # packages no longer include it in the message text.
                elif (getattr(e, 'code', None) == 'context_length_exceeded'
                      or "context_length_exceeded" in str(e).lower()):
                    logging.info("Context length exceeded. Trimming oldest message and retrying...")
                    if len(messages) > 2:
                        messages.pop(1)  # Remove oldest user/assistant message (after system message)
                    else:
                        logging.error("Cannot reduce messages further. Aborting.")
                        raise e
                else:
                    raise e
            except openai.APITimeoutError:
                raise
            except (openai.APIConnectionError, openai.InternalServerError) as e:
                if not transient_retries:
                    raise
                transient_retries -= 1
                logging.warning(f"OpenAI request failed ({type(e).__name__}). Retrying once.")
                time.sleep(1)

        choice = response.choices[0]
        return reply_text(choice.message.content, choice.finish_reason, args)

    @app.route('/webhook', methods=['POST'])
    def webhook():
        """Handle incoming webhook events from Mattermost."""
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'text': 'Invalid request'}), 400
        logging.debug(f"Webhook received: {data}")

        token = str(data.get("token") or "")
        if not hmac.compare_digest(token.encode(), args.outgoing_webhook_token.encode()):
            return jsonify({'text': 'Invalid token'}), 403
        if data.get("user_id") == mm_bot_id:
            return jsonify({}), 200

        post_id = data["post_id"]
        channel_id = data["channel_id"]
        root_id = post_id
        deadline = time.monotonic() + openai_time_budget(args)
        try:
            root_id = mm_driver.posts.get_post(post_id).get("root_id") or post_id
            post_message(channel_id, root_id, generate_reply(root_id, deadline))
        except Exception as e:
            # Tell the thread that no reply is coming. The error itself is
            # logged by Flask when it is raised again below.
            try:
                post_message(channel_id, root_id, error_notice(e))
            except Exception:
                logging.warning("Could not post the error notice to Mattermost.")
            raise
        return jsonify({}), 200

    return app

# ==========
# Main logic
# ==========
if __name__ == '__main__':
    load_dotenv()
else:
    sys.argv = ['mattergpt']

args = parse_args()
client = OpenAI(api_key=args.openai_api_key)
configure_logging(args)

mm_driver = init_mattermost_driver(args)
mm_bot_id = mm_driver.users.get_user('me')['id']
app = create_app(args, mm_driver, mm_bot_id)

if __name__ == '__main__':
    if args.gunicorn_path:
        subprocess.run([
            args.gunicorn_path,
            '--workers', str(args.workers),
            '--timeout', str(args.timeout),
            '--bind', f'{args.webhook_host}:{args.webhook_port}',
            'mattergpt:app'
        ])
    else:
        app.run(host=args.webhook_host, port=args.webhook_port, debug=args.debug)
