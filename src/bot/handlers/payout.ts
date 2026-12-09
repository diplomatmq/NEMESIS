import { Context, InlineKeyboard } from 'grammy';
import { ADMIN_IDS } from './admin';
import { payoutService, PayoutRecipient } from '../../game/PayoutService';

interface PayoutDraft {
  recipient: PayoutRecipient;
  timestamp: number;
}

// Admins that picked an owner in /payout and are now entering the amount.
const pendingPayout = new Map<number, PayoutDraft>();
const DRAFT_TTL_MS = 5 * 60 * 1000;

const RECIPIENT_LABELS: Record<PayoutRecipient, string> = {
  soun: 'Soun',
  egor: 'Егор',
};

/** /payout — records a payout to one of the owners (private chat, admins only). */
export async function handlePayout(ctx: Context) {
  if (!ctx.from || !ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }
  if (ctx.chat?.type !== 'private') {
    await ctx.reply('⚠️ Команда /payout работает только в личных сообщениях с ботом.', {
      reply_to_message_id: ctx.message?.message_id
    });
    return;
  }

  await ctx.reply('💸 С кого списать вывод?', {
    reply_markup: new InlineKeyboard()
      .text('Soun', 'payout_to:soun')
      .text('Егор', 'payout_to:egor'),
    reply_to_message_id: ctx.message?.message_id
  });
}

/** Handles the owner pick in the /payout wizard. */
export async function handlePayoutCallback(ctx: Context) {
  if (!ctx.from || !ctx.callbackQuery?.data) {
    return;
  }

  const match = /^payout_to:(soun|egor)$/.exec(ctx.callbackQuery.data);
  if (!match) {
    return;
  }

  if (!ADMIN_IDS.includes(ctx.from.id)) {
    await ctx.answerCallbackQuery('❌ Доступ запрещён');
    return;
  }

  const recipient = match[1] as PayoutRecipient;
  await ctx.answerCallbackQuery();
  pendingPayout.set(ctx.from.id, { recipient, timestamp: Date.now() });

  await ctx
    .editMessageText(
      `💸 ${RECIPIENT_LABELS[recipient]}\n\nОтправьте сумму вывода в звёздах (целое число).`
    )
    .catch(() => {});
}

/** Consumes the admin's amount answer during the /payout wizard. */
export async function handlePayoutTextInput(ctx: Context): Promise<boolean> {
  if (!ctx.from || !ctx.message?.text || ctx.chat?.type !== 'private') {
    return false;
  }

  const draft = pendingPayout.get(ctx.from.id);
  if (!draft) {
    return false;
  }

  if (Date.now() - draft.timestamp > DRAFT_TTL_MS) {
    pendingPayout.delete(ctx.from.id);
    return false;
  }

  const amount = Number(ctx.message.text.trim());
  if (!Number.isInteger(amount) || amount <= 0) {
    await ctx.reply('❌ Некорректная сумма. Отправьте целое число звёзд.', {
      reply_to_message_id: ctx.message?.message_id
    });
    return true;
  }

  pendingPayout.delete(ctx.from.id);
  try {
    const id = await payoutService.record(draft.recipient, amount, ctx.from.id);
    const totals = await payoutService.getTotals();
    await ctx.reply(
      `✅ Вывод #${id} записан.\n\n` +
        `👤 Получатель: ${RECIPIENT_LABELS[draft.recipient]}\n` +
        `💸 Сумма: ${amount} ⭐\n` +
        `📊 Всего выведено — Soun: ${totals.soun} ⭐, Егор: ${totals.egor} ⭐`,
      { reply_to_message_id: ctx.message?.message_id }
    );
  } catch (error: any) {
    await ctx.reply(`❌ Ошибка сохранения: ${error.message || 'Неизвестная ошибка'}`, {
      reply_to_message_id: ctx.message?.message_id
    });
  }
  return true;
}
