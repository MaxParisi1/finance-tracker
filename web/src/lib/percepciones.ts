/**
 * Percepción RG 5617 de los consumos en dólares.
 *
 * El resumen la cobra al cierre ("DB.RG 5617 30% ( 4578,00 )") y, si los
 * dólares se pagan en dólares, la devuelve en el resumen siguiente con el
 * mismo importe ("CR.RG 5617 30% M"). No es un gasto: no se carga ni se
 * ofrece para cargar, solo se muestra para saber si ya la devolvieron.
 */

export const RE_PERCEPCION = /^DB\.?\s*RG\s*5617/i
export const RE_DEVOLUCION = /^CR\.?\s*RG\s*5617/i

export interface Devolucion {
  fecha: string
  /** Negativo, como viene en el resumen. */
  monto: number
}

/**
 * Empareja cada percepción con su devolución: mismo importe al centavo y
 * posterior a la percepción. Cada devolución se usa una sola vez, así que dos
 * percepciones iguales no se dan por devueltas con un solo crédito.
 */
export function emparejarDevoluciones<T extends { id: string; fecha: string; monto: number }>(
  percepciones: T[],
  devoluciones: Devolucion[],
): Map<string, Devolucion> {
  const libres = [...devoluciones].sort((a, b) => a.fecha.localeCompare(b.fecha))
  const usadas = new Set<number>()
  const resultado = new Map<string, Devolucion>()
  for (const p of [...percepciones].sort((a, b) => a.fecha.localeCompare(b.fecha))) {
    const i = libres.findIndex((d, j) =>
      !usadas.has(j) && d.fecha >= p.fecha && Math.abs(Math.abs(d.monto) - p.monto) < 0.005)
    if (i >= 0) {
      usadas.add(i)
      resultado.set(p.id, libres[i])
    }
  }
  return resultado
}
