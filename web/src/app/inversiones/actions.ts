'use server'

import { randomUUID } from 'crypto'
import { revalidatePath } from 'next/cache'
import { getSupabaseServer } from '@/lib/supabase'
import { exigirSesion } from '@/lib/auth'

/**
 * Le pide al bot que lea los boletos y los precios nuevos.
 *
 * La base lo despierta en el momento (migración 024). Si el bot está caído, el
 * pedido queda y lo atiende cuando vuelve.
 */
export async function actualizarInversionesAction(): Promise<{ ok: true } | { error: string }> {
  exigirSesion()
  const { error } = await getSupabaseServer()
    .from('bot_estado')
    .upsert(
      { clave: 'inversiones_pedido', valor: { id: randomUUID() }, updated_at: new Date().toISOString() },
      { onConflict: 'clave' },
    )
  if (error) return { error: error.message }
  revalidatePath('/inversiones')
  return { ok: true }
}
