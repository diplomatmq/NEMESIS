import { Context } from 'grammy';
import { db } from '../../database/db';
import { ADMIN_IDS } from './admin';

interface MesDraft {
  step: 'id' | 'message';
  referrerId?: number;
  timestamp: number;
}

// Admins that are currently running the /mes broadcast wizard.
const pendingMes = new Map<number, MesDraft>();
const DRAFT_TTL_MS = 10 * 60 * 1000;

/** /mes — broadcast to a player's referrals (private chat, admins only). */
export async function handleMes(ctx: Context) {
  if (!ctx.from || !ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }
  if (ctx.chat?.type !== 'private') {
    await ctx.reply('⚠️ Команда /mes работает только в личных сообщениях с ботом.', {
      reply_to_message_id: ctx.message?.message_id
    });
    return;
  }

  pendingMes.set(ctx.from.id, { step: 'id', timestamp: Date.now() });
  await ctx.reply(
    '✉️ Рассылка рефералам.\n\nШаг 1/2: отправьте Telegram ID игрока — сообщение получат все, у кого в поле ref_by стоит этот ID.',
    { reply_to_message_id: ctx.message?.message_id }
  );
}

/** Consumes the admin's answers during the /mes wizard. */
export async function handleMesTextInput(ctx: Context): Promise<boolean> {
  if (!ctx.from || !ctx.message?.text || ctx.chat?.type !== 'private') {
    return false;
  }

  const draft = pendingMes.get(ctx.from.id);
  if (!draft) {
    return false;
  }

  if (Date.now() - draft.timestamp > DRAFT_TTL_MS) {
    pendingMes.delete(ctx.from.id);
    return false;
  }

  const text = ctx.message.text.trim();

  if (draft.step === 'id') {
    const id = Number(text);
    if (!Number.isInteger(id) || id === 0) {
      await ctx.reply('❌ Некорректный ID. Отправьте числовой Telegram ID.', {
        reply_to_message_id: ctx.message?.message_id
      });
      return true;
    }

    let count = 0;
    try {
      const result = await db.query('SELECT COUNT(*)::int AS n FROM app_players WHERE ref_by = $1', [id]);
      count = result.rows[0]?.n ?? 0;
    } catch (error) {
      console.error('❌ /mes count failed:', error);
      pendingMes.delete(ctx.from.id);
      await ctx.reply('❌ Не удалось посчитать рефералов. Попробуйте позже.', {
        reply_to_message_id: ctx.message?.message_id
      });
      return true;
    }

    if (count === 0) {
      pendingMes.delete(ctx.from.id);
      await ctx.reply(`ℹ️ У игрока ${id} нет рефералов.`, {
        reply_to_message_id: ctx.message?.message_id
      });
      return true;
    }

    draft.referrerId = id;
    draft.step = 'message';
    draft.timestamp = Date.now();
    await ctx.reply(`Шаг 2/2: рефералов найдено — ${count}. Отправьте текст сообщения для рассылки.`, {
      reply_to_message_id: ctx.message?.message_id
    });
    return true;
  }

  const referrerId = draft.referrerId!;
  pendingMes.delete(ctx.from.id);
  await ctx.reply('⏳ Рассылка запущена. Отчёт придёт после завершения.', {
    reply_to_message_id: ctx.message?.message_id
  });
  void runMesBroadcast(ctx, referrerId, text);
  return true;
}

async function runMesBroadcast(ctx: Context, referrerId: number, message: string): Promise<void> {
  const adminId = ctx.from!.id;
  try {
    const result = await db.query('SELECT id FROM app_players WHERE ref_by = $1 ORDER BY id', [referrerId]);
    const ids: number[] = result.rows.map((row: { id: string | number }) => Number(row.id));

    let sent = 0;
    let failed = 0;
    for (const uid of ids) {
      try {
        await ctx.api.sendMessage(uid, message, { link_preview_options: { is_disabled: true } });
        sent += 1;
      } catch {
        failed += 1;
      }
      await new Promise((resolve) => setTimeout(resolve, 50));
    }

    await ctx.api.sendMessage(
      adminId,
      `✅ Рассылка рефералам ${referrerId} завершена.\n\nОтправлено: ${sent}\nНе доставлено: ${failed}`,
      { link_preview_options: { is_disabled: true } }
    );
  } catch (error: any) {
    console.error('❌ /mes broadcast failed:', error);
    try {
      await ctx.api.sendMessage(adminId, `❌ Рассылка прервана: ${error?.message || 'неизвестная ошибка'}`);
    } catch {
      // ignore
    }
  }
}
