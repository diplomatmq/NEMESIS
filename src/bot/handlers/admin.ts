import { Context, Api } from 'grammy';
import { paymentService } from '../../payment/PaymentService';
import { markdownToTelegramHtml } from '../../game/HealthBar';
import { CUSTOM_EMOJI, ce } from '../../game/CustomEmoji';
import { formatBossIcon } from '../../game/BossSystem';
import { seasonService } from '../../game/SeasonService';
import { slotMachineService } from '../../game/SlotMachineService';
import { referralService } from '../../game/ReferralService';
import { payoutService } from '../../game/PayoutService';
import { chatGameService } from '../../game/ChatGameService';
import { UserModel } from '../../database/models/User';

export const ADMIN_IDS = [793216884, 678418106];

/** Send a direct message to every administrator, ignoring individual failures. */
export async function notifyAdmins(api: Api, text: string): Promise<void> {
  for (const adminId of ADMIN_IDS) {
    try {
      await api.sendMessage(adminId, text, { parse_mode: 'HTML' });
    } catch (error) {
      console.error(`❌ Failed to notify admin ${adminId}:`, error);
    }
  }
}

export async function handleDbStats(ctx: Context) {
  if (!ctx.from) {
    return;
  }

  // Check if user is admin
  if (!ADMIN_IDS.includes(ctx.from.id)) {
    return; // Silently ignore for non-admins
  }

  try {
    const stats = await paymentService.getDatabaseStats();

    // Referral chats claim their share first (their full unpaid balance, even
    // when it is still below the payout minimum); Soun and Egor split the rest.
    const referrals = await referralService.getAllStatuses();
    const referralObligations = referrals.reduce((sum, referral) => sum + referral.owed, 0);

    // Partners (mini-app bloggers) earn a percent of their referrals' spending.
    // Their total earned is taken out of the pool before Soun/Egor split it.
    const partners = await paymentService.getPartnerStats();
    const partnerEarnedTotal = partners.reduce((sum, p) => sum + p.earned, 0);
    const partnerDueTotal = partners.reduce((sum, p) => sum + p.due, 0);

    const remainder = Math.max(0, stats.totalStars - referralObligations - partnerEarnedTotal);

    // Stars already withdrawn by each owner are deducted from their share, so the
    // reported amount is what is still left to pay out ("списано" once withdrawn).
    const payouts = await payoutService.getTotals();
    const sounShare = Math.max(0, Math.floor(remainder * 0.75) - payouts.soun);
    const egorShare = Math.max(0, Math.floor(remainder * 0.25) - payouts.egor);

    let message =
      `📊 **Статистика базы данных**\n\n` +
      `👥 **Пользователей основного бота:** ${stats.totalPlayers}\n` +
      `🎮 **Игроков мини-аппа:** ${stats.miniAppPlayers}\n` +
      `💬 **Чатов:** ${stats.totalChats} (без личных)\n\n` +
      `⭐ **Всего звёзд:** ${stats.totalStars}\n` +
      `   └ Чат-игра: ${stats.chatStars} ⭐\n` +
      `   └ Мини-приложение: ${stats.appStars} ⭐\n\n` +
      `${ce(CUSTOM_EMOJI.gold, '💰')} **Распределение:**\n` +
      `• Доля Soun: **${sounShare}** ⭐ (75%, списано ${payouts.soun} ⭐)\n` +
      `• Доля Егор: **${egorShare}** ⭐ (25%, списано ${payouts.egor} ⭐)`;

    if (partners.length > 0) {
      message += `\n\n🤝 **Партнёры** (заработано: ${partnerEarnedTotal} ⭐, к выводу: ${partnerDueTotal} ⭐):\n`;
      for (const p of partners) {
        const status = p.active ? '' : ' 🚫';
        const name = p.username ? `@${p.username}` : p.name;
        message += `• ${name}${status} — код \`${p.code}\` — ${p.pct}% — ${p.earned} ⭐ (к выводу ${p.due} ⭐, рефов: ${p.refs})\n`;
      }
    }

    if (referrals.length > 0) {
      message += `\n\n📈 **Реферальные чаты** (к выводу: ${referralObligations} ⭐):\n`;
      for (const referral of referrals) {
        message += `• Чат ${referral.chat_telegram_id} — ${referral.percent}% — ${referral.owed} ⭐\n`;
      }
    }

    await ctx.reply(markdownToTelegramHtml(message), { 
      parse_mode: 'HTML',
      reply_to_message_id: ctx.message?.message_id
    });
  } catch (error) {
    console.error('❌ Error getting DB stats:', error);
    await ctx.reply('❌ Ошибка получения статистики', {
      reply_to_message_id: ctx.message?.message_id
    });
  }
}

export async function handleTop(ctx: Context) {
  if (!ctx.from || !ctx.chat) {
    return;
  }

  try {
    // Get global top 5
    const globalTop = await paymentService.getGlobalTopPlayers(5);
    
    // Get chat top 5 (only if not a private chat)
    let chatTop: any[] = [];
    if (ctx.chat.type !== 'private') {
      chatTop = await paymentService.getChatTopPlayers(ctx.chat.id, 5);
    }

    let message = `🏆 **ТОП-5 ИГРОКОВ**\n\n`;
    message += `${ce(CUSTOM_EMOJI.planet, '🌍')} **Глобальный топ:**\n`;
    
    if (globalTop.length === 0) {
      message += `*Пока нет игроков*\n`;
    } else {
      globalTop.forEach(player => {
        const medal = player.rank === 1 ? '🥇' : player.rank === 2 ? '🥈' : player.rank === 3 ? '🥉' : '🏅';
        const name = player.username 
          ? `<a href="https://t.me/${player.username}">${player.username}</a>`
          : player.first_name || `User ${player.telegram_id}`;
        const pin = player.active_pin ? `${formatBossIcon(player.active_pin.boss_config ?? {})} ` : '';
        message += `${medal} **#${player.rank}** ${pin}${name}\n`;
        message += `   └ ${ce(CUSTOM_EMOJI.class, '🎭')} ${player.class_name} • ${ce(CUSTOM_EMOJI.floor, '🏰')} Этаж ${player.floor} • ${ce(CUSTOM_EMOJI.attack, '⚔️')} ${player.total_attack}\n`;
      });
    }

    if (ctx.chat.type !== 'private' && chatTop.length > 0) {
      message += `\n💬 **Топ этого чата:**\n`;
      chatTop.forEach(player => {
        const medal = player.rank === 1 ? '🥇' : player.rank === 2 ? '🥈' : player.rank === 3 ? '🥉' : '🏅';
        const name = player.username 
          ? `<a href="https://t.me/${player.username}">${player.username}</a>` 
          : player.first_name || `User ${player.telegram_id}`;
        const pin = player.active_pin ? `${formatBossIcon(player.active_pin.boss_config ?? {})} ` : '';
        message += `${medal} **#${player.rank}** ${pin}${name}\n`;
        message += `   └ ${ce(CUSTOM_EMOJI.class, '🎭')} ${player.class_name} • ${ce(CUSTOM_EMOJI.floor, '🏰')} Этаж ${player.floor} • ${ce(CUSTOM_EMOJI.attack, '⚔️')} ${player.total_attack}\n`;
      });
    }

    await ctx.reply(markdownToTelegramHtml(message), { 
      parse_mode: 'HTML',
      reply_to_message_id: ctx.message?.message_id
    });
  } catch (error) {
    console.error('❌ Error getting top players:', error);
    await ctx.reply('❌ Ошибка получения топа игроков', {
      reply_to_message_id: ctx.message?.message_id
    });
  }
}

/**
 * /sstart — starts a new tournament. Only administrators may call it, and only
 * from a private chat with the bot.
 */
export async function handleSeasonStart(ctx: Context) {
  if (!ctx.from) {
    return;
  }

  if (!ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }

  if (ctx.chat?.type !== 'private') {
    await ctx.reply('⚠️ Команда /sstart работает только в личных сообщениях с ботом.');
    return;
  }

  try {
    // Ask where to start the season: chat or mini app
    await ctx.reply(
      '🏁 **Запуск нового сезона**\n\n' +
      'Где начать сезон?',
      {
        parse_mode: 'Markdown',
        reply_markup: {
          inline_keyboard: [
            [
              { text: '💬 Чат-игра', callback_data: 'season_start_chat' },
              { text: '🎮 Мини-приложение', callback_data: 'season_start_app' }
            ],
            [
              { text: '🌐 Оба варианта', callback_data: 'season_start_both' }
            ]
          ]
        }
      }
    );
  } catch (error: any) {
    console.error('❌ Error starting season:', error);
    await ctx.reply(`❌ Ошибка запуска сезона: ${error.message || 'Неизвестная ошибка'}`);
  }
}

/**
 * Handle season start callback queries
 */
export async function handleSeasonStartCallback(ctx: Context) {
  if (!ctx.from || !ctx.callbackQuery) {
    return;
  }

  const data = ctx.callbackQuery.data;
  if (!data?.startsWith('season_start_')) {
    return;
  }

  if (!ADMIN_IDS.includes(ctx.from.id)) {
    await ctx.answerCallbackQuery({ text: '❌ Доступ запрещён' });
    return;
  }

  await ctx.answerCallbackQuery();

  try {
    const mode = data.replace('season_start_', '') as 'chat' | 'app' | 'both';
    const result = await seasonService.startSeason(ctx.api, mode);
    
    await ctx.editMessageText(result, { parse_mode: 'Markdown' });
  } catch (error: any) {
    console.error('❌ Error starting season:', error);
    await ctx.editMessageText(`❌ Ошибка запуска сезона: ${error.message || 'Неизвестная ошибка'}`);
  }
}

/**
 * /admin — provides admin panel with access to mini app (test mode)
 */
export async function handleAdminCommand(ctx: Context) {
  if (!ctx.from) {
    return;
  }

  if (!ADMIN_IDS.includes(ctx.from.id)) {
    return; // Silently ignore for non-admins
  }

  const miniAppUrl = process.env.WEBAPP_URL || 'https://ebashnya.win';
  
  await ctx.reply(
    '🔐 **Админ-панель**\n\n' +
    'Доступ к мини-приложению для тестирования:',
    {
      parse_mode: 'Markdown',
      reply_markup: {
        inline_keyboard: [
          [
            { 
              text: '🎮 Открыть мини-приложение', 
              web_app: { url: miniAppUrl }
            }
          ],
          [
            { text: '📊 Статистика БД', callback_data: 'admin_dbstats' }
          ]
        ]
      }
    }
  );
}

/**
 * /giveitem <telegram_id|@username> [count] — grants random items to a player,
 * used to compensate for a drop that failed after the spin was consumed.
 * Administrators only.
 */
export async function handleGiveItem(ctx: Context) {
  if (!ctx.from || !ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }

  const args = (ctx.message?.text ?? '').split(/\s+/).slice(1);
  if (args.length === 0) {
    await ctx.reply('Использование: /giveitem <telegram_id|@username> [кол-во]');
    return;
  }

  const count = Math.min(Math.max(parseInt(args[1] ?? '1', 10) || 1, 1), 10);
  const target = args[0].startsWith('@')
    ? await UserModel.findByUsername(args[0].slice(1))
    : await UserModel.findByTelegramId(Number(args[0]));

  if (!target) {
    await ctx.reply('❌ Игрок не найден в базе данных.');
    return;
  }

  try {
    const items = await slotMachineService.grantRandomItems(Number(target.telegram_id), count);

    try {
      const list = items.map((item) => `• ${item.name} (${item.rarity})`).join('\n');
      await ctx.api.sendMessage(
        Number(target.telegram_id),
        `🎁 Компенсация\n\nВам выдан предмет за сбой в Лотах:\n${list}\n\nПроверьте инвентарь: /status`,
        { link_preview_options: { is_disabled: true } }
      );
    } catch (error) {
      console.error('⚠️ Failed to notify compensated player:', error);
    }

    const summary = items.map((item) => `${item.name} (${item.rarity})`).join(', ');
    await ctx.reply(`✅ Выдано предметов: ${items.length}\n${summary}`);
  } catch (error: any) {
    console.error('❌ Error granting items:', error);
    await ctx.reply(`❌ Ошибка выдачи: ${error.message || 'Неизвестная ошибка'}`);
  }
}

/**
 * /nftgive <telegram_id|@username> — guarantees that the player's next defeated
 * boss drops an NFT. Administrators only.
 */
export async function handleNftGive(ctx: Context) {
  if (!ctx.from || !ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }

  const args = (ctx.message?.text ?? '').split(/\s+/).slice(1);
  if (args.length === 0) {
    await ctx.reply('Использование: /nftgive <telegram_id|@username>');
    return;
  }

  const target = args[0].startsWith('@')
    ? await UserModel.findByUsername(args[0].slice(1))
    : await UserModel.findByTelegramId(Number(args[0]));

  if (!target) {
    await ctx.reply('❌ Игрок не найден в базе данных.');
    return;
  }

  await UserModel.setNftGuarantee(target.id, true);

  const name = target.username ? `@${target.username}` : target.first_name || `id: ${target.telegram_id}`;
  await ctx.reply(`🎖 Гарантированный NFT выдан игроку ${name}\nВыпадет за следующего убитого босса.`);
}

/**
 * /chat <chat_id> — turns the in-chat text game off (or back on) for a group.
 * While off, status/attack/defense and the game menus do not answer there; the
 * mini-app features (/boss, /massacre, notifications) keep working.
 * Administrators only, meant to be called from a private chat with the bot.
 */
export async function handleChatToggle(ctx: Context) {
  if (!ctx.from || !ADMIN_IDS.includes(ctx.from.id)) {
    return;
  }

  const replyOptions = { reply_to_message_id: ctx.message?.message_id };
  const args = (ctx.message?.text ?? '').split(/\s+/).slice(1);
  const chatId = Number(args[0]);

  if (!args[0] || !Number.isInteger(chatId) || chatId === 0) {
    await ctx.reply('Использование: /chat <chat_id>\nПример: /chat -1001234567890', replyOptions);
    return;
  }

  try {
    const disabled = await chatGameService.toggle(chatId);
    await ctx.reply(
      disabled
        ? `🚫 Чат ${chatId}: чат-игра выключена.\nСтатус, атака, защита и меню там больше не отвечают.`
        : `✅ Чат ${chatId}: чат-игра снова включена.`,
      replyOptions
    );
  } catch (error: any) {
    console.error('❌ Error toggling chat game:', error);
    await ctx.reply(`❌ Ошибка: ${error.message || 'не удалось сохранить'}`, replyOptions);
  }
}
