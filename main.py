import discord
from discord.ext import commands
from discord import app_commands
import google.generativeai as genai
import os
from dotenv import load_dotenv
import asyncio
from loguru import logger
import aiohttp
import json
import database as db

logger.add("bot.log", rotation="10 MB", level="INFO", format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}")

load_dotenv()
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SERVER_ID_STR = os.getenv("DISCORD_SERVER_ID")

if not DISCORD_BOT_TOKEN or not GEMINI_API_KEY:
    logger.critical("Не найдены DISCORD_BOT_TOKEN или GEMINI_API_KEY в .env файле! Завершение работы.")
    exit()

if not SERVER_ID_STR:
    logger.warning("DISCORD_SERVER_ID не найден в .env. Команды будут глобальными.")
    SERVER_ID = None
else:
    SERVER_ID = int(SERVER_ID_STR)

try:
    genai.configure(api_key=GEMINI_API_KEY)
    generation_config = {
        "temperature": 1,
        "top_p": 0.95,
        "top_k": 64,
        "max_output_tokens": 8192,
        "response_mime_type": "text/plain",
    }
    model = genai.GenerativeModel(model_name="gemini-2.5-flash", generation_config=generation_config)
    logger.info("Модель Gemini успешно настроена.")
except Exception as e:
    logger.critical(f"Ошибка при настройке Gemini: {e}")
    exit()

intents = discord.Intents.default()
intents.messages = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

DEFAULT_SYSTEM_PROMPT = "Ты — полезный и дружелюбный ассистент."

@bot.event
async def on_ready():
    await db.initialize_database()
    if SERVER_ID:
        guild = discord.Object(id=SERVER_ID)
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        logger.info(f"Слэш-команды успешно синхронизированы для сервера с ID: {SERVER_ID}")
    else:
        await bot.tree.sync()
        logger.warning("ID сервера не указан в .env! Команды синхронизированы глобально (может занять до часа).")
    logger.info(f"Бот {bot.user} успешно запущен и подключен к Discord.")
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="ваши вопросы"))

@bot.tree.command(name="prompt", description="Устанавливает новую 'личность' для бота в этом канале.")
@app_commands.describe(prompt="Системный промпт, определяющий поведение бота. Например: 'Говори как пират'.")
@app_commands.checks.has_permissions(administrator=True)
async def set_prompt(interaction: discord.Interaction, prompt: str):
    channel_id = interaction.channel_id
    await db.update_session(channel_id, prompt, json.dumps([]))
    embed = discord.Embed(
        title="Личность обновлена",
        description=f"Теперь в этом канале я буду придерживаться следующей инструкции:\n\n> {prompt}",
        color=discord.Color.green()
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)
    logger.info(f"Администратор {interaction.user} сменил промпт в канале {channel_id}.")

@set_prompt.error
async def on_set_prompt_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("У вас нет прав администратора для использования этой команды.", ephemeral=True)

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not bot.user.mentioned_in(message):
        return

    user_message = message.content.replace(f'<@!{bot.user.id}>', '').strip()

    if not user_message and not message.attachments:
        await message.reply("Привет! Чтобы я ответил, задайте вопрос или прикрепите файл после моего упоминания.", mention_author=False)
        return

    channel_id = message.channel.id
    session_data = await db.get_session(channel_id)
    system_prompt = DEFAULT_SYSTEM_PROMPT
    history = []

    if session_data:
        system_prompt, history_json = session_data
        history = json.loads(history_json)

    chat_session = model.start_chat(history=history)
    
    async with message.channel.typing():
        try:
            content_parts = []
            if message.attachments:
                async with aiohttp.ClientSession() as session:
                    for attachment in message.attachments:
                        async with session.get(attachment.url) as resp:
                            if resp.status == 200:
                                file_bytes = await resp.read()
                                content_parts.append({
                                    "mime_type": attachment.content_type,
                                    "data": file_bytes
                                })
                            else:
                                logger.warning(f"Не удалось загрузить вложение: {attachment.url}")
            
            final_prompt = user_message
            if not history and user_message:
                final_prompt = f"{system_prompt}\n\nПользователь: {user_message}"
            
            if final_prompt:
                content_parts.append(final_prompt)

            response = await asyncio.to_thread(chat_session.send_message, content_parts)
            response_text = response.text

            new_history = chat_session.history
            serializable_history = [
                {'role': msg.role, 'parts': [part.text for part in msg.parts if hasattr(part, 'text')]} 
                for msg in new_history
            ]
            await db.update_session(channel_id, system_prompt, json.dumps(serializable_history))

        except Exception as e:
            logger.error(f"Ошибка при обращении к API Gemini: {e}")
            response_text = "Произошла ошибка при обработке вашего запроса. Пожалуйста, попробуйте позже."

        embed = discord.Embed(description=response_text, color=0xFFFFFF)
        embed.timestamp = discord.utils.utcnow()

        try:
            await message.reply(embed=embed, mention_author=False)
        except discord.errors.Forbidden:
            logger.error(f"Недостаточно прав для отправки сообщения в канал {channel_id}")

bot.run(DISCORD_BOT_TOKEN)