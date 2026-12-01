import logging

import asyncpg
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from claw.agent.router import RouterAgent
from claw.db.conversations import find_conversation_by_external

logger = logging.getLogger(__name__)


def create_telegram_app(
    token: str,
    router_agent: RouterAgent,
    pool: asyncpg.Pool,
) -> Application:
    app = Application.builder().token(token).build()

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("Hello! I'm Claw. How can I help?")

    async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = str(update.effective_chat.id)
        user_message = update.message.text

        # Find existing conversation or create new one
        conv = await find_conversation_by_external(pool, "telegram", chat_id)
        conversation_id = conv["id"] if conv else None

        try:
            _agent_id, conv_id, stream = await router_agent.route(
                user_message,
                conversation_id=conversation_id,
                source="telegram",
                external_id=chat_id,
            )

            # Collect full response (Telegram doesn't support streaming)
            full_response: list[str] = []
            async for chunk in stream:
                full_response.append(chunk.content)
                if chunk.done:
                    break

            response_text = "".join(full_response)
            if response_text:
                # Telegram message limit is 4096 chars
                for i in range(0, len(response_text), 4096):
                    await update.message.reply_text(response_text[i : i + 4096])
            else:
                await update.message.reply_text("I couldn't generate a response. Please try again.")

        except Exception:
            logger.exception("Error handling Telegram message")
            await update.message.reply_text("Something went wrong. Please try again.")

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    return app
