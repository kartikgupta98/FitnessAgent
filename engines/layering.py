"""
Build 4 — HabitLayeringEngine: eligibility checks, new habit suggestions,
intensity upgrades, morning plan integration.
"""
import json
import re
from datetime import date, timedelta

from database import SheetDB
from prompts import SUGGEST_HABIT_PROMPT, INTENSITY_UPGRADE_PROMPT, LAYERING_ANNOUNCEMENT_PROMPT
from config import LLM_MODEL


class HabitLayeringEngine:
    """
    Progressive habit layering with hardcoded eligibility rules (NOT LLM-decided).
    """

    MIN_DAYS_BETWEEN_HABITS = 3
    MAX_DAYS_BETWEEN_HABITS = 5
    MIN_COMPLETION_RATE = 0.8
    MIN_STABLE_DAYS = 3
    MIN_DAYS_FOR_NUTRITION = 14
    MAX_HABITS = 5

    def __init__(self, db_ref: SheetDB, llm_client):
        self.db = db_ref
        self.client = llm_client

    def _call_llm(self, system_prompt: str, messages: list) -> str:
        response = self.client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "system", "content": system_prompt}] + messages,
            temperature=0.7,
            max_tokens=500,
        )
        return response.choices[0].message.content

    # ── Eligibility Check ──

    def check_eligibility(self, user_id: str) -> dict:
        user = self.db.get_user(user_id)
        if not user:
            return self._ineligible("User not found.")

        current_habits = user.get("current_habits", [])
        days_active = int(user.get("days_active", 0))
        state = user.get("state", "")
        profile = user.get("profile", {})

        if state != "ACTIVE":
            return self._ineligible(f"User is in {state} state, not ACTIVE.")

        if not current_habits:
            return self._ineligible("No current habits. User needs onboarding first.")

        habit_layer_date_str = profile.get("_habit_layer_date", None)
        if habit_layer_date_str:
            try:
                last_added = date.fromisoformat(habit_layer_date_str)
                days_since = (date.today() - last_added).days
            except (ValueError, TypeError):
                days_since = days_active
        else:
            days_since = days_active

        if days_since < self.MIN_DAYS_BETWEEN_HABITS:
            return self._ineligible(
                f"Only {days_since} days since last habit addition. Need at least {self.MIN_DAYS_BETWEEN_HABITS}."
            )

        completion_rate = self._get_recent_completion_rate(user_id, self.MIN_STABLE_DAYS)

        if completion_rate < self.MIN_COMPLETION_RATE:
            return self._ineligible(
                f"Recent completion rate is {completion_rate:.0%}. Need {self.MIN_COMPLETION_RATE:.0%}+ for {self.MIN_STABLE_DAYS} days."
            )

        at_max = len(current_habits) >= self.MAX_HABITS
        if at_max:
            return {
                "eligible_for_new_habit": False,
                "eligible_for_upgrade": True,
                "reason": f"At max habits ({self.MAX_HABITS}). Can upgrade intensity instead.",
                "completion_rate": completion_rate,
                "days_since_last_addition": days_since,
                "current_habit_count": len(current_habits),
            }

        return {
            "eligible_for_new_habit": True,
            "eligible_for_upgrade": True,
            "reason": f"Eligible! {completion_rate:.0%} completion, {days_since} days since last addition.",
            "completion_rate": completion_rate,
            "days_since_last_addition": days_since,
            "current_habit_count": len(current_habits),
        }

    def _ineligible(self, reason: str) -> dict:
        return {
            "eligible_for_new_habit": False,
            "eligible_for_upgrade": False,
            "reason": reason,
            "completion_rate": 0.0,
            "days_since_last_addition": 0,
            "current_habit_count": 0,
        }

    def _get_recent_completion_rate(self, user_id: str, days: int) -> float:
        try:
            all_plans = self.db.plans.get_all_records()
            user_plans = [p for p in all_plans if str(p["user_id"]) == str(user_id)]
            recent = user_plans[-days:] if len(user_plans) >= days else user_plans
            if not recent:
                return 0.0
            total_pct = sum(float(p.get("completion_pct", 0)) for p in recent)
            return total_pct / len(recent)
        except Exception:
            return 0.0

    def _get_plan_history(self, user_id: str, days: int = 7) -> str:
        try:
            all_plans = self.db.plans.get_all_records()
            user_plans = [p for p in all_plans if str(p["user_id"]) == str(user_id)]
            recent = user_plans[-days:] if len(user_plans) > days else user_plans
            if not recent:
                return "No previous plans."
            lines = []
            for p in recent:
                lines.append(f"- {p.get('date', '?')}: {p.get('status', '?')} ({int(float(p.get('completion_pct', 0)) * 100)}%)")
            return "\n".join(lines)
        except Exception:
            return "No plan history available."

    # ── New Habit Suggestion ──

    def suggest_new_habit(self, user_id: str) -> dict:
        user = self.db.get_user(user_id)
        profile = user.get("profile", {})
        goal = profile.get("goal", "your fitness goal")
        maturity = user.get("fitness_maturity", "beginner")
        current_habits = user.get("current_habits", [])
        days_active = int(user.get("days_active", 0))
        streak = int(user.get("streak", 0))

        prompt = SUGGEST_HABIT_PROMPT.format(
            profile=json.dumps(profile, indent=2),
            maturity=maturity,
            goal=goal,
            days_active=days_active,
            current_habits="\n".join([f"  - {h}" for h in current_habits]),
            plan_history=self._get_plan_history(user_id),
        )

        response = self._call_llm(prompt, [{"role": "user", "content": "What habit should I add next?"}])

        try:
            cleaned = re.sub(r'^```json\s*', '', response.strip())
            cleaned = re.sub(r'\s*```$', '', cleaned)
            suggestion = json.loads(cleaned)
        except json.JSONDecodeError:
            suggestion = {
                "new_habit": "10-minute bodyweight routine",
                "category": "exercise",
                "why_now": "Adding variety to complement your current habits.",
                "estimated_time": "10 minutes",
                "difficulty_relative": "same",
            }

        # Enforce nutrition rule
        if suggestion.get("category") == "nutrition" and days_active < self.MIN_DAYS_FOR_NUTRITION:
            prompt_no_nutrition = prompt + "\n\nIMPORTANT: Do NOT suggest a nutrition habit. Suggest exercise, mobility, or mindset instead."
            response = self._call_llm(prompt_no_nutrition, [{"role": "user", "content": "What non-nutrition habit should I add next?"}])
            try:
                cleaned = re.sub(r'^```json\s*', '', response.strip())
                cleaned = re.sub(r'\s*```$', '', cleaned)
                suggestion = json.loads(cleaned)
            except json.JSONDecodeError:
                suggestion["category"] = "exercise"
                suggestion["new_habit"] = "10-minute bodyweight routine"

        announcement_prompt = LAYERING_ANNOUNCEMENT_PROMPT.format(
            profile=json.dumps(profile, indent=2),
            goal=goal,
            current_habits="\n".join([f"  - {h}" for h in current_habits]),
            new_habit=suggestion["new_habit"],
            why_now=suggestion.get("why_now", "Time to add something new."),
            days_active=days_active,
            streak=streak,
        )
        announcement = self._call_llm(announcement_prompt, [{"role": "user", "content": "Announce the new habit to me."}])

        return {
            "suggestion": suggestion,
            "announcement": announcement,
            "category": suggestion.get("category", "exercise"),
        }

    # ── Add Habit ──

    def add_habit(self, user_id: str, new_habit: str) -> dict:
        user = self.db.get_user(user_id)
        current_habits = user.get("current_habits", [])
        profile = user.get("profile", {})
        updated_habits = current_habits + [new_habit]
        profile["_habit_layer_date"] = date.today().isoformat()

        self.db.update_user(user_id, {"current_habits": updated_habits, "profile": profile})
        self.db.save_message(user_id, "assistant", f"New habit added: {new_habit}", "habit_layering")

        return {
            "message": (
                f"✅ New habit added to your routine!\n\nYour active habits ({len(updated_habits)}):\n"
                + "\n".join([f"  {i + 1}. {h}" for i, h in enumerate(updated_habits)])
            ),
            "habits": updated_habits,
            "habit_count": len(updated_habits),
        }

    # ── Intensity Upgrade ──

    def check_intensity_upgrade(self, user_id: str, habit_index: int = 0) -> dict:
        user = self.db.get_user(user_id)
        current_habits = user.get("current_habits", [])
        if habit_index >= len(current_habits):
            return {"should_upgrade": False, "current_version": "", "upgraded_version": None, "upgrade_type": "none", "reasoning": "Habit not found."}

        habit = current_habits[habit_index]
        profile = user.get("profile", {})
        prompt = INTENSITY_UPGRADE_PROMPT.format(
            profile=json.dumps(profile, indent=2),
            maturity=user.get("fitness_maturity", "beginner"),
            goal=profile.get("goal", "your fitness goal"),
            days_active=int(user.get("days_active", 0)),
            habit=habit,
            completion_history=self._get_plan_history(user_id, 7),
            streak=int(user.get("streak", 0)),
        )
        response = self._call_llm(prompt, [{"role": "user", "content": f"Should I upgrade this habit: '{habit}'?"}])

        try:
            cleaned = re.sub(r'^```json\s*', '', response.strip())
            cleaned = re.sub(r'\s*```$', '', cleaned)
            result = json.loads(cleaned)
        except json.JSONDecodeError:
            result = {"should_upgrade": False, "reasoning": "Could not determine.", "current_version": habit, "upgraded_version": None, "upgrade_type": "none"}
        return result

    def apply_intensity_upgrade(self, user_id: str, habit_index: int, new_version: str) -> dict:
        user = self.db.get_user(user_id)
        current_habits = user.get("current_habits", [])
        profile = user.get("profile", {})
        if habit_index >= len(current_habits):
            return {"message": "Habit not found.", "old_habit": "", "new_habit": "", "habits": current_habits}

        old_habit = current_habits[habit_index]
        current_habits[habit_index] = new_version
        profile["_habit_layer_date"] = date.today().isoformat()

        self.db.update_user(user_id, {"current_habits": current_habits, "profile": profile})
        self.db.save_message(user_id, "assistant", f"Habit upgraded: '{old_habit}' → '{new_version}'", "habit_upgrade")

        return {
            "message": f"⬆️ Habit upgraded!\n\n  Before: {old_habit}\n  After:  {new_version}\n\nYou've earned this — your consistency made this possible. 💪",
            "old_habit": old_habit,
            "new_habit": new_version,
            "habits": current_habits,
        }

    # ── Morning Plan Integration ──

    def evaluate_before_morning_plan(self, user_id: str) -> dict:
        eligibility = self.check_eligibility(user_id)

        if not eligibility["eligible_for_new_habit"] and not eligibility["eligible_for_upgrade"]:
            return {"action": "none", "details": None, "announcement": None, "_reason": eligibility["reason"]}

        days_since = eligibility["days_since_last_addition"]

        if eligibility["eligible_for_new_habit"] and days_since >= self.MIN_DAYS_BETWEEN_HABITS:
            suggestion_result = self.suggest_new_habit(user_id)
            return {
                "action": "add_habit",
                "details": suggestion_result["suggestion"],
                "announcement": suggestion_result["announcement"],
            }

        if eligibility["eligible_for_upgrade"]:
            upgrade_result = self.check_intensity_upgrade(user_id, habit_index=0)
            if upgrade_result.get("should_upgrade"):
                return {"action": "upgrade_habit", "details": upgrade_result, "announcement": None}

        return {"action": "none", "details": None, "announcement": None, "_reason": "No action needed."}
