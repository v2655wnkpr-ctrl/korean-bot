import logging
import os
from datetime import datetime, timedelta, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from database import async_session
from models import Lesson, Student, LessonSlot, Homework, HomeworkDone

TEACHER_ID = 8611242980 # ID КОРЕЙСКОГО БОТА
LAST_HW_REMINDER_FILE = "last_hw_reminder.txt"

scheduler = AsyncIOScheduler()

def now_msk() -> datetime:
    # Возвращает текущее время по Москве (UTC+3)
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)

async def check_payment_reminders(bot):
    """Проверяет остаток абонемента и напоминает об оплате (раз в день в 12:00)"""
    now = now_msk()
    if now.hour != 12:
        return

    try:
        async with async_session() as session:
            q_st = select(Student).where(
                Student.paid_lessons <= 1,
                Student.tg_id != TEACHER_ID
            )
            students = (await session.execute(q_st)).scalars().all()
            
            for st in students:
                if st.last_payment_reminder:
                    days_since = (now - st.last_payment_reminder).days
                    if days_since < 3: # Напоминаем раз в 3 дня
                        continue
                
                text = (
                    f"⚠️ <b>Напоминание об оплате</b>\n\n"
                    f"У вас осталось занятий: <b>{st.paid_lessons or 0}</b>.\n"
                    f"Чтобы занятия не прекратились, пожалуйста, продлите абонемент."
                )
                
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="💳 Перейти к оплате", callback_data="pay:single:req")]
                ])
                
                try:
                    await bot.send_message(st.tg_id, text, reply_markup=kb, parse_mode="HTML")
                    st.last_payment_reminder = now
                    await session.commit()
                except Exception as e:
                    logging.error(f"Ошибка отправки напоминания об оплате {st.tg_id}: {e}")
    except Exception as e:
        logging.error(f"Ошибка в планировщике оплат: {e}")

async def check_homework_reminders(bot):
    """Проверяет невыполненные ДЗ и напоминает (срабатывает раз в день в 18:00 по МСК)"""
    try:
        async with async_session() as session:
            q_st = select(Student).where(
                Student.tg_id != TEACHER_ID, 
                Student.hw_reminder_enabled == True
            )
            students = (await session.execute(q_st)).scalars().all()
            
            for st in students:
                if st.tg_id == TEACHER_ID: continue
                    
                q_hw = select(Homework)
                all_hws = (await session.execute(q_hw)).scalars().all()
                
                uncompleted = []
                for hw in all_hws:
                    targets = (await session.execute(select(HomeworkTarget).where(HomeworkTarget.homework_id == hw.id))).scalars().all()
                    target_ids = [t.student_id for t in targets]
                    
                    # ⚠️ ТУТ ГЛАВНОЕ ИЗМЕНЕНИЕ: 
                    # Напоминание приходит ТОЛЬКО если ученик явно добавлен в список.
                    # Если список пустой (выбрали "Всем") — напоминаний не будет никому.
                    if st.id not in target_ids:
                        continue
                        
                    q_done = select(HomeworkDone).where(
                        HomeworkDone.homework_id == hw.id,
                        HomeworkDone.student_id == st.id
                    )
                    if not (await session.execute(q_done)).scalar_one_or_none():
                        uncompleted.append(hw.title)

                if uncompleted:
                    hw_list = "\n".join([f"• {title}" for title in uncompleted])
                    text = (
                        f"📚 <b>Напоминание о домашнем задании!</b>\n\n"
                        f"Ты еще не сдал:\n{hw_list}\n\n"
                        f"Зайди в раздел «Домашки», чтобы выполнить их. 👇"
                    )
                    try:
                        await bot.send_message(st.tg_id, text, parse_mode="HTML")
                    except Exception as e:
                        logging.error(f"Ошибка отправки ДЗ {st.tg_id}: {e}")
    except Exception as e:
        logging.error(f"Ошибка в рассылке ДЗ: {e}")

async def check_lessons(bot):
    """Проверяет занятия, напоминания, автосписание и чистит старые слоты"""
    now = now_msk()
    try:
        async with async_session() as session:
            
            # --- 1. АВТОМАТИЧЕСКОЕ ЗАКРЫТИЕ ПРОСРОЧЕННЫХ СЛОТОВ ---
            q_expired_slots = select(LessonSlot).where(
                LessonSlot.is_booked == False, 
                LessonSlot.datetime_start < now
            )
            expired_slots = (await session.execute(q_expired_slots)).scalars().all()
            
            if expired_slots:
                for slot in expired_slots:
                    await session.delete(slot)
                await session.commit()

            # --- 2. РАБОТА С ЗАНЯТИЯМИ ---
            q = select(Lesson).where(
                Lesson.datetime_start >= now - timedelta(hours=3),
                Lesson.datetime_start <= now + timedelta(hours=24)
            )
            lessons = (await session.execute(q)).scalars().all()
            
            for lesson in lessons:
                st = (await session.execute(select(Student).where(Student.id == lesson.student_id))).scalar_one_or_none()
                if not st: continue
                
                # --- АВТОСПИСАНИЕ С АБОНЕМЕНТА ---
                if not lesson.is_done and lesson.datetime_start < now - timedelta(hours=1):
                    lesson.is_done = True
                    balance_before = st.paid_lessons or 0
                    
                    if balance_before > 0:
                        st.paid_lessons = balance_before - 1
                    
                    await session.commit()
                    
                    try:
                        await bot.send_message(
                            TEACHER_ID,
                            f"✅ Урок проведен!\n"
                            f"👤 Ученик: {st.full_name}\n"
                            f"📅 {lesson.datetime_start.strftime('%d.%m %H:%M')}\n"
                            f"💳 Остаток на абонементе: {st.paid_lessons or 0} зан."
                        )
                    except Exception:
                        pass
                    continue
                
                # --- НАПОМИНАНИЯ О ЗАНЯТИИ ---
                # ИСПРАВЛЕНО: используем custom_hours_before вместо lesson_reminder_hours
                remind_hours = st.custom_hours_before if st.custom_hours_before is not None else 2
                
                local_lesson_time = lesson.datetime_start + timedelta(hours=st.timezone_offset)
                local_now = now + timedelta(hours=st.timezone_offset)
                
                diff_minutes = (local_lesson_time - local_now).total_seconds() / 60
                
                # 1. Напоминание за N часов
                target_minutes = remind_hours * 60
                if (target_minutes - 1) < diff_minutes <= target_minutes:
                    text_st = (
                        f"🔔 Напоминание: у тебя занятие через {remind_hours} ч.\n\n"
                        f"📅 {local_lesson_time.strftime('%d.%m %H:%M')}\n"
                        f"📚 {lesson.title}"
                    )
                    try:
                        await bot.send_message(st.tg_id, text_st)
                    except Exception:
                        pass
                        
                # 2. Ссылка на урок за 30 минут
                if 29 < diff_minutes <= 30:
                    # ТУТ ТВОЯ ССЫЛКА НА КОРЕЙСКИЙ УРОК
                    link = "https://telemost.yandex.ru/j/30468872120431"
                    
                    text_st_link = (
                        f"🔗 Скоро урок! Подключайся:\n\n"
                        f"📅 {local_lesson_time.strftime('%H:%M')}\n"
                        f"Ссылка: {link}"
                    )
                    try:
                        await bot.send_message(st.tg_id, text_st_link)
                    except Exception:
                        pass
                        
                    text_tch = (
                        f"🔔 Скоро урок у ученика: {st.full_name}\n"
                        f"📅 Время: {local_lesson_time.strftime('%d.%m %H:%M')}\n"
                        f"Ссылка: {link}"
                    )
                    try:
                        await bot.send_message(TEACHER_ID, text_tch)
                    except Exception:
                        pass
    except Exception as e:
        logging.error(f"Ошибка в планировщике занятий: {e}")

def start_scheduler(bot):
    scheduler.add_job(check_lessons, 'interval', minutes=1, args=[bot])
    scheduler.add_job(check_homework_reminders, 'interval', minutes=1, args=[bot])
    scheduler.add_job(check_payment_reminders, 'interval', minutes=1, args=[bot])
    scheduler.start()
    logging.info("Планировщик запущен")