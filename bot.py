"""
Fitness Coaching Agent — Flask + Telegram Webhook Application
=============================================================
Main entry point for Render deployment.
Integrates Builds 1-4 with Telegram bot handlers.
"""
import json
import logging
import asyncio
import threading
from datetime import date

from flask import Flask, request, jsonify
from groq import Groq
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

import config
from database import db
from engines.onboarding import coach_graph, CoachState
from engines.daily import DailyCoachingEngine
from engines.negotiation import NegotiationEngine
from engines.recovery import RecoveryEngine
from engines.layering import HabitLayeringEngine

# ── Logging ──
logging.basicConfig(
    format="%(asctime)s – %(name)s – %(levelname)s – %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── LLM Client ──
groq_client = Groq(api_key=config.GROQ_API_KEY)

# ── Engines ──
daily_engine = DailyCoachingEngine(db_ref=db, llm_client=groq_client)
negotiation_engine = NegotiationEngine(db_ref=db, llm_client=groq_client)
recovery_engine = RecoveryEngine(db_ref=db, llm_client=groq_client)
habit_engine = HabitLayeringEngine(db_ref=db, llm_client=groq_client)

# ── Persistent async event loop running on a background thread ──
# This is the correct way to bridge sync Flask with async python-telegram-bot.
_loop = asyncio.new_event_loop()


def _start_loop(loop):
    asyncio.set_event_loop(loop)
    loop.run_forever()


_thread = threading.Thread(target=_start_loop, args=(_loop,), daemon=True)
_thread.start()


def run_async(coro):
    """Schedule a coroutine on the persistent background event loop and wait for the result."""
    future = asyncio.run_coroutine_threadsafe(coro, _loop)
    return future.result(timeout=120)  # 2 min timeout for LLM calls


# ===================================================================
# TELEGRAM HANDLERS
# ===================================================================

async def start_command(update: Update, context):
    """Handle /start — create user and begin onboarding."""
    user_id = str(update.effective_user.id)
    existing = db.get_user(user_id)

    if existing and existing.get("state") != "ONBOARDING":
        await update.message.reply_text(
            f"Welcome back! You're already set up.\n"
            f"Use /plan for today's plan or /status for your dashboard.\n"
            f"Use /reset to start fresh."
        )
        return

    if not existing:
        db.create_user(user_id)

    await update.message.reply_text(
        "Hey there! 👋 I'm your personal fitness coach.\n\n"
        "I'm going to get to know you a bit so I can create a plan that actually fits YOUR life.\n\n"
        "Let's start simple — what's your main fitness goal? "
        "(e.g., lose weight, build muscle, just get more active, feel healthier…)"
    )
    db.save_message(user_id, "assistant",
        "Hey there! I'm your personal fitness coach. What's your main fitness goal?",
        "onboarding")


async def plan_command(update: Update, context):
    """Handle /plan — generate morning plan with optional habit layering."""
    user_id = str(update.effective_user.id)
    user = db.get_user(user_id)

    if not user:
        await update.message.reply_text("Please /start first!")
        return

    if user.get("state") == "PAUSED":
        await update.message.reply_text(
            "Your plan is currently paused. Send /resume to pick up where you left off!")
        return

    if user.get("state") not in ["ACTIVE", "RECOVERY"]:
        await update.message.reply_text(
            "Let's finish setting up first! Tell me about yourself so I can build your plan.")
        return

    # ── Build 4: Check habit layering BEFORE generating plan ──
    layering_msg = ""
    if user.get("state") == "ACTIVE":
        try:
            evaluation = habit_engine.evaluate_before_morning_plan(user_id)
            if evaluation["action"] == "add_habit":
                new_habit = evaluation["details"]["new_habit"]
                add_result = habit_engine.add_habit(user_id, new_habit)
                layering_msg = f"{evaluation['announcement']}\n\n{add_result['message']}\n\n{'─' * 30}\n\n"
            elif evaluation["action"] == "upgrade_habit":
                details = evaluation["details"]
                if details.get("should_upgrade") and details.get("upgraded_version"):
                    upgrade_result = habit_engine.apply_intensity_upgrade(
                        user_id, 0, details["upgraded_version"]
                    )
                    layering_msg = f"{upgrade_result['message']}\n\n{'─' * 30}\n\n"
        except Exception as e:
            logger.error(f"Habit layering error for {user_id}: {e}")

    # Generate morning plan
    result = daily_engine.generate_morning_plan(user_id)

    full_message = layering_msg + result["message"]
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Looks good!", callback_data="accept_plan")],
        [InlineKeyboardButton("🔄 I want to negotiate", callback_data="negotiate_plan")],
        [InlineKeyboardButton("❌ Didn't do it", callback_data="missed_today")],
    ])
    await update.message.reply_text(full_message, reply_markup=keyboard)


async def checkin_command(update: Update, context):
    """Handle /checkin — evening check-in."""
    user_id = str(update.effective_user.id)
    user = db.get_user(user_id)

    if not user or user.get("state") not in ["ACTIVE", "RECOVERY"]:
        await update.message.reply_text("You need an active plan first. Try /plan!")
        return

    response = daily_engine.generate_evening_checkin(user_id)

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("😅 Too easy", callback_data="difficulty_easy"),
         InlineKeyboardButton("👌 Just right", callback_data="difficulty_right"),
         InlineKeyboardButton("😤 Too hard", callback_data="difficulty_hard")],
    ])
    await update.message.reply_text(response, reply_markup=keyboard)


async def status_command(update: Update, context):
    """Handle /status — show user dashboard."""
    user_id = str(update.effective_user.id)
    user = db.get_user(user_id)

    if not user:
        await update.message.reply_text("Please /start first!")
        return

    profile = user.get("profile", {})
    habits = user.get("current_habits", [])
    habits_str = "\n".join([f"  • {h}" for h in habits]) if habits else "  • None yet"
    today_plan = user.get("today_plan", {})
    tasks = today_plan.get("tasks", [])
    completed = sum(1 for t in tasks if t.get("completed"))

    status = (
        f"📊 Your Dashboard\n"
        f"{'─' * 25}\n"
        f"🎯 Goal: {profile.get('goal', 'Not set')}\n"
        f"📈 Level: {user.get('fitness_maturity', 'Not classified')}\n"
        f"🔥 Streak: {user.get('streak', 0)} days\n"
        f"📅 Days active: {user.get('days_active', 0)}\n"
        f"📋 Today: {completed}/{len(tasks)} tasks done\n"
        f"{'─' * 25}\n"
        f"🏃 Active habits:\n{habits_str}\n"
        f"{'─' * 25}\n"
        f"💡 State: {user.get('state', '?')} | {user.get('daily_sub_state', '—')}"
    )
    await update.message.reply_text(status)


async def reset_command(update: Update, context):
    """Handle /reset — clear all user data."""
    user_id = str(update.effective_user.id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Yes, reset everything", callback_data="confirm_reset"),
         InlineKeyboardButton("❌ Cancel", callback_data="cancel_reset")],
    ])
    await update.message.reply_text(
        "Are you sure? This will delete all your data and start from scratch.",
        reply_markup=keyboard,
    )


async def resume_command(update: Update, context):
    """Handle /resume — resume from PAUSED state."""
    user_id = str(update.effective_user.id)
    user = db.get_user(user_id)

    if not user:
        await update.message.reply_text("Please /start first!")
        return

    if user.get("state") != "PAUSED":
        await update.message.reply_text("You're not paused! Use /plan for today's plan.")
        return

    result = recovery_engine.handle_resume(user_id)
    await update.message.reply_text(result["message"])


async def pause_command(update: Update, context):
    """Handle /pause — manually pause the coaching."""
    user_id = str(update.effective_user.id)
    user = db.get_user(user_id)

    if not user:
        await update.message.reply_text("Please /start first!")
        return

    db.update_user(user_id, {"state": "PAUSED"})
    await update.message.reply_text(
        "Got it — your plan is paused. ⏸️\n"
        "Your progress is saved. Send /resume whenever you're ready to get back at it.\n"
        "No pressure. 💛"
    )


# ===================================================================
# BUTTON CALLBACK HANDLER
# ===================================================================

async def handle_button(update: Update, context):
    """Handle all inline keyboard button presses."""
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = str(query.from_user.id)
    user = db.get_user(user_id)

    if not user:
        await query.edit_message_text("Something went wrong. Please /start again.")
        return

    # ── Plan Acceptance ──
    if data == "accept_plan":
        today_str = date.today().isoformat()
        db.update_user(user_id, {"daily_sub_state": "PLAN_ACCEPTED", "negotiation_round": 0})
        db.update_plan(user_id, today_str, {"status": "accepted"})

        today_plan = user.get("today_plan", {})
        tasks = today_plan.get("tasks", [])
        buttons = []
        for t in tasks:
            status = "✅" if t.get("completed") else "⬜"
            buttons.append([InlineKeyboardButton(
                f"{status} {t['description'][:50]}",
                callback_data=f"complete_{t['id'] - 1}"
            )])
        keyboard = InlineKeyboardMarkup(buttons)
        await query.edit_message_text(
            "Great! Here are your tasks. Tap each one when you complete it! 💪",
            reply_markup=keyboard,
        )

    # ── Task Completion ──
    elif data.startswith("complete_"):
        idx = int(data.split("_")[1])
        result = daily_engine.complete_task(user_id, idx)

        if result["all_done"]:
            # Build 3: Track recovery if in RECOVERY state
            if user.get("state") == "RECOVERY":
                recovery_result = recovery_engine.track_recovery_completion(user_id)
                await query.edit_message_text(
                    f"{result['message']}\n\n{'─' * 30}\n\n{recovery_result['message']}"
                )
            else:
                await query.edit_message_text(result["message"])
        else:
            # Refresh task buttons
            refreshed_user = db.get_user(user_id)
            tasks = refreshed_user.get("today_plan", {}).get("tasks", [])
            buttons = []
            for t in tasks:
                status = "✅" if t.get("completed") else "⬜"
                buttons.append([InlineKeyboardButton(
                    f"{status} {t['description'][:50]}",
                    callback_data=f"complete_{t['id'] - 1}"
                )])
            keyboard = InlineKeyboardMarkup(buttons)
            await query.edit_message_text(result["message"], reply_markup=keyboard)

    # ── Negotiation ──
    elif data == "negotiate_plan":
        db.update_user(user_id, {"daily_sub_state": "NEGOTIATING", "negotiation_round": 1})
        await query.edit_message_text(
            "No problem — tell me what you'd like to change about today's plan. "
            "I'm listening 👂"
        )

    elif data == "neg_continue":
        await query.edit_message_text(
            "Okay, tell me more about what you'd prefer. What would work better for you today?"
        )

    elif data == "neg_accept_original":
        result = negotiation_engine.accept_original(user_id)
        today_plan = result.get("plan", {})
        tasks = today_plan.get("tasks", [])
        buttons = []
        for t in tasks:
            status = "✅" if t.get("completed") else "⬜"
            buttons.append([InlineKeyboardButton(
                f"{status} {t['description'][:50]}",
                callback_data=f"complete_{t['id'] - 1}"
            )])
        keyboard = InlineKeyboardMarkup(buttons) if buttons else None
        await query.edit_message_text(
            f"{result['message']}\n\nTap each task when you complete it!",
            reply_markup=keyboard,
        )

    elif data in ("neg_choose_a", "neg_choose_b"):
        option = "a" if data == "neg_choose_a" else "b"
        result = negotiation_engine.accept_option(user_id, option)
        new_plan = result.get("plan", {})
        tasks = new_plan.get("tasks", []) if new_plan else []
        buttons = []
        for t in tasks:
            buttons.append([InlineKeyboardButton(
                f"⬜ {t['description'][:50]}",
                callback_data=f"complete_{t['id'] - 1}"
            )])
        keyboard = InlineKeyboardMarkup(buttons) if buttons else None
        await query.edit_message_text(
            f"{result['message']}\n\nTap each task when you complete it!",
            reply_markup=keyboard,
        )

    elif data == "neg_reject_both":
        result = negotiation_engine.handle_negotiation(user_id, "Neither option works for me.")
        buttons = []
        if result.get("buttons"):
            buttons = [[InlineKeyboardButton(b["text"], callback_data=b["data"]) for b in result["buttons"]]]
        keyboard = InlineKeyboardMarkup(buttons) if buttons else None
        await query.edit_message_text(result["message"], reply_markup=keyboard)

    elif data == "neg_own_thing":
        result = negotiation_engine.do_own_thing(user_id)
        await query.edit_message_text(result["message"])

    # ── Missed Today (Build 3) ──
    elif data == "missed_today":
        buttons = [[InlineKeyboardButton(b["text"], callback_data=b["data"])]
                    for b in recovery_engine.get_miss_reason_buttons()]
        keyboard = InlineKeyboardMarkup(buttons)
        await query.edit_message_text(
            "No worries at all. Can you tell me why?", reply_markup=keyboard
        )

    elif data.startswith("miss_"):
        reason_key = data.replace("miss_", "")
        result = recovery_engine.handle_miss_reason(user_id, reason_key)

        if result["trigger_scaledown"]:
            scaledown = recovery_engine.trigger_scale_down(user_id)
            # Show scaled plan with task buttons
            scaled_plan = scaledown.get("scaled_plan", {})
            tasks = scaled_plan.get("tasks", [])
            buttons = []
            for t in tasks:
                buttons.append([InlineKeyboardButton(
                    f"⬜ {t['description'][:50]}",
                    callback_data=f"complete_{t['id'] - 1}"
                )])
            keyboard = InlineKeyboardMarkup(buttons) if buttons else None
            await query.edit_message_text(
                f"{result['message']}\n\n{'─' * 30}\n\n{scaledown['message']}",
                reply_markup=keyboard,
            )
        else:
            await query.edit_message_text(result["message"])

    # ── Difficulty Feedback (Check-in) ──
    elif data.startswith("difficulty_"):
        difficulty = data.replace("difficulty_", "")
        feedback_msgs = {
            "easy": "Noted — too easy! 📝 I'll ramp things up a bit tomorrow. 💪",
            "right": "Perfect — that's exactly where we want to be! 🎯",
            "hard": "Heard — I'll dial it back slightly tomorrow. You still showed up, that's what matters. 👏",
        }
        msg = feedback_msgs.get(difficulty, "Thanks for the feedback!")
        db.save_message(user_id, "user", f"Difficulty: {difficulty}", "feedback")
        db.save_message(user_id, "assistant", msg, "feedback")
        await query.edit_message_text(msg)

    # ── Reset ──
    elif data == "confirm_reset":
        try:
            all_users = db.users.get_all_records()
            for i, row in enumerate(all_users):
                if str(row["user_id"]) == user_id:
                    db.users.delete_rows(i + 2)
                    break
        except Exception as e:
            logger.error(f"Reset error: {e}")
        await query.edit_message_text(
            "🔄 All data cleared! Send /start to begin fresh."
        )

    elif data == "cancel_reset":
        await query.edit_message_text("Reset cancelled. You're still good! 👍")


# ===================================================================
# MESSAGE HANDLER (text messages during various states)
# ===================================================================

async def handle_message(update: Update, context):
    """Route text messages based on user state."""
    user_id = str(update.effective_user.id)
    text = update.message.text
    user = db.get_user(user_id)

    if not user:
        await update.message.reply_text("Please send /start to begin!")
        return

    state = user.get("state", "")
    sub_state = user.get("daily_sub_state", "")

    # ── ONBOARDING / CLASSIFYING ──
    if state in ("ONBOARDING", "CLASSIFYING"):
        db.save_message(user_id, "user", text, "onboarding")
        messages = db.get_recent_messages(user_id, limit=20)

        graph_state: CoachState = {
            "user_id": user_id,
            "state": state,
            "daily_sub_state": "",
            "profile": user.get("profile", {}),
            "fitness_maturity": user.get("fitness_maturity", ""),
            "current_habits": user.get("current_habits", []),
            "messages": messages,
            "today_plan": {},
            "negotiation_round": 0,
            "consecutive_misses": 0,
            "streak": 0,
            "coach_response": "",
            "days_active": 0,
        }

        result = coach_graph.invoke(graph_state)

        db.update_user(user_id, {
            "state": result["state"],
            "profile": result["profile"],
            "fitness_maturity": result.get("fitness_maturity", ""),
            "current_habits": result.get("current_habits", []),
            "days_active": result.get("days_active", 0),
        })
        db.save_message(user_id, "assistant", result["coach_response"], "onboarding")
        response_text = result["coach_response"]

        if result["state"] == "ACTIVE":
            response_text += "\n\nYou're all set! 🎉 Send /plan tomorrow morning for your first daily plan."

        await update.message.reply_text(response_text)

    # ── NEGOTIATING ──
    elif sub_state == "NEGOTIATING":
        result = negotiation_engine.handle_negotiation(user_id, text)
        buttons = []
        if result.get("buttons"):
            buttons = [[InlineKeyboardButton(b["text"], callback_data=b["data"])]
                       for b in result["buttons"]]
        keyboard = InlineKeyboardMarkup(buttons) if buttons else None
        await update.message.reply_text(result["message"], reply_markup=keyboard)

    # ── PAUSED ──
    elif state == "PAUSED":
        await update.message.reply_text(
            "Your plan is paused. Send /resume when you're ready to get back at it! 💪"
        )

    # ── RECOVERY ──
    elif state == "RECOVERY":
        response = daily_engine.handle_freeform_chat(user_id, text)
        await update.message.reply_text(response)

    # ── ACTIVE (general chat) ──
    elif state == "ACTIVE":
        response = daily_engine.handle_freeform_chat(user_id, text)
        await update.message.reply_text(response)

    else:
        await update.message.reply_text(
            "I'm not sure where we are. Send /start to begin or /status to check."
        )


# ===================================================================
# ERROR HANDLER
# ===================================================================

async def error_handler(update, context):
    """Log errors from the bot."""
    logger.error(f"Update {update} caused error: {context.error}")


# ===================================================================
# FLASK APP + WEBHOOK SETUP
# ===================================================================

flask_app = Flask(__name__)

# Build the Telegram Application
tg_app = (
    Application.builder()
    .token(config.BOT_TOKEN)
    .build()
)

# Register handlers
tg_app.add_handler(CommandHandler("start", start_command))
tg_app.add_handler(CommandHandler("plan", plan_command))
tg_app.add_handler(CommandHandler("checkin", checkin_command))
tg_app.add_handler(CommandHandler("status", status_command))
tg_app.add_handler(CommandHandler("reset", reset_command))
tg_app.add_handler(CommandHandler("resume", resume_command))
tg_app.add_handler(CommandHandler("pause", pause_command))
tg_app.add_handler(CallbackQueryHandler(handle_button))
tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
tg_app.add_error_handler(error_handler)

# Initialize the Telegram application on the background loop
run_async(tg_app.initialize())
logger.info("Telegram application initialized successfully.")


@flask_app.route("/")
def index():
    return "Fitness Coach Bot is running! 🏋️"


@flask_app.route(config.WEBHOOK_PATH, methods=["POST"])
def webhook():
    """Receive Telegram updates via webhook."""
    try:
        update = Update.de_json(request.get_json(force=True), tg_app.bot)
        run_async(tg_app.process_update(update))
    except Exception as e:
        logger.error(f"Error processing update: {e}")
    return jsonify({"ok": True})


@flask_app.route("/set_webhook")
def set_webhook():
    """One-time setup: register the webhook URL with Telegram."""
    webhook_url = f"{config.RENDER_EXTERNAL_URL}{config.WEBHOOK_PATH}"
    try:
        result = run_async(tg_app.bot.set_webhook(url=webhook_url))
        return jsonify({"ok": result, "webhook_url": webhook_url})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
    flask_app.run(host="0.0.0.0", port=config.PORT)
