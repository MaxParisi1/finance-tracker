import type { Inversiones, Tenencia } from '@/lib/queries'
import { ZONA } from '@/lib/fechas'
import { cn, formatARS, formatDate, monthLabel } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'

const numero = (n: number, decimales: number) =>
  n.toLocaleString('es-AR', { minimumFractionDigits: decimales, maximumFractionDigits: decimales })

const signo = (n: number) => (n > 0 ? '+' : '')

/** Días de calendario entre dos YYYY-MM-DD. En UTC para que no dependa del servidor. */
function diasEntre(desde: string, hasta: string): number {
  return Math.round((Date.parse(hasta) - Date.parse(desde)) / 86_400_000)
}

function falta(dias: number): string {
  if (dias <= 0) return 'Vence hoy'
  if (dias === 1) return 'Mañana'
  if (dias < 60) return `En ${dias} días`
  return `En ${Math.round(dias / 30.4)} meses`
}

function Ganancia({ costo, valor, className }: { costo: number; valor: number; className?: string }) {
  const ganancia = valor - costo
  return (
    <p className={cn('tabular', ganancia >= 0 ? 'text-success' : 'text-destructive', className)}>
      {signo(ganancia)}{formatARS(ganancia)} ({signo(ganancia)}{numero((ganancia / costo) * 100, 1)}%)
    </p>
  )
}

function Tarjeta({ titulo, children }: { titulo: string; children: React.ReactNode }) {
  return (
    <div className="rounded-xl border border-border bg-card px-4 py-3">
      <p className="text-xs text-muted-foreground">{titulo}</p>
      {children}
    </div>
  )
}

function Seccion({ titulo, children }: { titulo: string; children: React.ReactNode }) {
  return (
    <section>
      <h2 className="text-sm font-semibold text-foreground mb-3">{titulo}</h2>
      <div className="rounded-xl border border-border bg-card divide-y divide-border">{children}</div>
    </section>
  )
}

export default function InversionesView({
  fecha, actualizado, tenencias, aportes, hoy,
}: Omit<Inversiones, 'pedido'> & { hoy: string }) {
  // Las que tienen costo y precio: un total que mezcle las demás daría una ganancia falsa.
  const comparables = tenencias.filter(
    (t): t is Tenencia & { costo_ars: number; valor_ars: number } =>
      t.costo_ars != null && t.valor_ars != null,
  )
  const costo = comparables.reduce((s, t) => s + t.costo_ars, 0)
  const valorComparable = comparables.reduce((s, t) => s + t.valor_ars, 0)
  const valor = tenencias.reduce((s, t) => s + (t.valor_ars ?? 0), 0)
  const sinPrecio = tenencias.filter(t => t.valor_ars == null).map(t => t.ticker)
  const sinCosto = tenencias.filter(t => t.costo_ars == null).map(t => t.ticker)
  const precioViejo = tenencias.filter(t => t.precio_al && t.precio_al !== fecha).map(t => t.ticker)
  const neto = aportes.reduce((s, a) => s + a.aportado - a.retirado, 0)
  // La foto se saca a pedido: si no es de hoy, los importes tampoco.
  const deHoy = fecha === hoy
  const vencimientos = tenencias.filter(
    (t): t is Tenencia & { vencimiento: string } => t.vencimiento != null && t.vencimiento >= hoy,
  )

  return (
    <div className="space-y-6">
      {tenencias.length === 0 ? (
        <div className="rounded-xl border border-border bg-card px-4 py-8 text-center text-sm text-muted-foreground">
          {fecha ? 'No tenés títulos en cartera.' : 'Todavía no se leyeron los boletos de Balanz. Tocá Actualizar.'}
        </div>
      ) : (
        <>
          <div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <Tarjeta titulo={deHoy || !fecha ? 'Vale hoy' : `Valía el ${formatDate(fecha)}`}>
                <p className="font-display text-2xl text-foreground mt-1 tabular">{formatARS(valor)}</p>
              </Tarjeta>
              <Tarjeta titulo="Pagaste">
                <p className="font-display text-2xl text-foreground mt-1 tabular">{formatARS(costo)}</p>
              </Tarjeta>
              <Tarjeta titulo="Ganancia">
                {costo > 0
                  ? <Ganancia costo={costo} valor={valorComparable} className="font-display text-xl mt-1" />
                  : <p className="text-sm text-muted-foreground mt-1">Sin datos</p>}
              </Tarjeta>
            </div>
            <p className="text-xs text-muted-foreground mt-2">
              {actualizado && `Actualizado el ${new Date(actualizado).toLocaleString('es-AR', {
                timeZone: ZONA, day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
              })}. `}
              Ganancia en pesos, sin descontar la inflación. No incluye fondos comunes ni el saldo
              sin invertir de la cuenta.
              {sinPrecio.length > 0 && ` Sin precio, fuera del total: ${sinPrecio.join(', ')}.`}
              {precioViejo.length > 0 && ` Con un precio de días anteriores: ${precioViejo.join(', ')}.`}
              {sinCosto.length > 0 && ` Comprado en dólares, fuera de la ganancia: ${sinCosto.join(', ')}.`}
            </p>
          </div>

          <Seccion titulo="Tu cartera">
            {tenencias.map(t => (
              <div key={t.ticker} className="flex items-start justify-between gap-4 px-4 py-3">
                <div className="min-w-0">
                  <p className="text-sm font-medium text-foreground">{t.ticker}</p>
                  <p className="text-xs text-muted-foreground truncate">{t.descripcion}</p>
                  <p className="text-xs text-muted-foreground mt-0.5 tabular">
                    {numero(t.cantidad, 0)} × {t.precio == null ? 'sin precio' : `$ ${numero(t.precio, t.precio < 100 ? 4 : 2)}`}
                    {t.precio_al && t.precio_al !== fecha && ` (precio del ${formatDate(t.precio_al)})`}
                  </p>
                </div>
                <div className="text-right shrink-0">
                  <p className="text-sm font-medium text-foreground tabular">
                    {t.valor_ars == null ? '—' : formatARS(t.valor_ars)}
                  </p>
                  {t.costo_ars != null && t.valor_ars != null && (
                    <Ganancia costo={t.costo_ars} valor={t.valor_ars} className="text-xs mt-0.5" />
                  )}
                </div>
              </div>
            ))}
          </Seccion>

          {vencimientos.length > 0 && (
            <Seccion titulo="Vencimientos">
              {vencimientos.map(t => {
                const dias = diasEntre(hoy, t.vencimiento)
                return (
                  <div key={t.ticker} className="flex items-center justify-between gap-4 px-4 py-3">
                    <div>
                      <p className="text-sm font-medium text-foreground tabular">{formatDate(t.vencimiento)}</p>
                      <p className="text-xs text-muted-foreground">
                        {t.ticker}{t.valor_ars != null && ` · ${deHoy ? 'hoy vale' : 'valía'} ${formatARS(t.valor_ars)}`}
                      </p>
                    </div>
                    <Badge variant={dias <= 7 ? 'warning' : 'secondary'}>{falta(dias)}</Badge>
                  </div>
                )
              })}
            </Seccion>
          )}
        </>
      )}

      {aportes.length > 0 && (
        <Seccion titulo="Aportes a Balanz">
          {aportes.map(a => {
            const [anio, mes] = a.mes.split('-').map(Number)
            return (
              <div key={a.mes} className="flex items-center justify-between gap-4 px-4 py-3 text-sm">
                <div>
                  <p className="text-foreground">{monthLabel(mes, anio)}</p>
                  {a.retirado > 0 && (
                    <p className="text-xs text-muted-foreground tabular">
                      {a.aportado > 0 && `Pusiste ${formatARS(a.aportado)} · `}Retiraste {formatARS(a.retirado)}
                    </p>
                  )}
                </div>
                <span className="font-medium text-foreground tabular">{formatARS(a.aportado - a.retirado)}</span>
              </div>
            )
          })}
          <div className="flex items-center justify-between px-4 py-3 text-sm font-semibold text-foreground">
            <span>Total neto</span>
            <span className="tabular">{formatARS(neto)}</span>
          </div>
          <p className="px-4 py-3 text-xs text-muted-foreground">
            Lo que pasaste de BBVA a Balanz menos lo que volvió, en los últimos 12 meses. No ve
            movimientos en dólares ni con otras cuentas.
          </p>
        </Seccion>
      )}
    </div>
  )
}
