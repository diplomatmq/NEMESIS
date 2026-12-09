import { db } from '../database/db';

/** The two owners the star pool is split between. */
export type PayoutRecipient = 'soun' | 'egor';

export interface PayoutTotals {
  soun: number;
  egor: number;
}

export class PayoutService {
  /** Records a payout and returns its id. */
  async record(recipient: PayoutRecipient, amount: number, createdBy: number): Promise<number> {
    const result = await db.query(
      `INSERT INTO owner_payouts (recipient, amount, created_by)
       VALUES ($1, $2, $3)
       RETURNING id`,
      [recipient, amount, createdBy]
    );
    return Number(result.rows[0].id);
  }

  /** Total stars withdrawn per owner. */
  async getTotals(): Promise<PayoutTotals> {
    const result = await db.query(
      `SELECT recipient, COALESCE(SUM(amount), 0) AS total
       FROM owner_payouts
       GROUP BY recipient`
    );
    const totals: PayoutTotals = { soun: 0, egor: 0 };
    for (const row of result.rows as Array<{ recipient: string; total: string }>) {
      if (row.recipient === 'soun' || row.recipient === 'egor') {
        totals[row.recipient] = Number(row.total);
      }
    }
    return totals;
  }
}

export const payoutService = new PayoutService();
