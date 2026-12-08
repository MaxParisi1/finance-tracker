import { type ClassValue, clsx } from 'clsx'
import { twMerge } from 'tailwind-merge'

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export const MONTH_NAMES = [
  'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
  'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
]

export const MONTH_NAMES_CAP = MONTH_NAMES.map(
  m => m.charAt(0).toUpperCase() + m.slice(1),
)

export const MEDIO_PAGO_LABELS: Record<string, string> = {
  credito_ars: 'Crédito ARS',
  credito_usd: 'Crédito USD',
  debito: 'Débito',
  efectivo_ars: 'Efectivo ARS',
  efectivo_usd: 'Efectivo USD',
  transferencia: 'Transferencia',
}

/**
 * Pesos con separadores argentinos. Por defecto sin centavos; con `exacto`
 * muestra siempre los dos decimales (para saber cuánto transferir justo).
 */
export function formatARS(amount: number, { exacto = false }: { exacto?: boolean } = {}): string {
  const decimales = exacto ? 2 : 0
  return new Intl.NumberFormat('es-AR', {
    style: 'currency',
    currency: 'ARS',
    minimumFractionDigits: decimales,
    maximumFractionDigits: decimales,
  }).format(amount)
}

export function formatDate(dateStr: string): string {
  const [year, month, day] = dateStr.split('-')
  return `${day}/${month}/${year}`
}

export function monthLabel(mes: number, anio: number): string {
  return `${MONTH_NAMES_CAP[mes - 1]} ${anio}`
}
