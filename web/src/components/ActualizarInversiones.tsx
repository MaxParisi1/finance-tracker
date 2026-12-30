'use client'

import { useEffect, useTransition } from 'react'
import { useRouter } from 'next/navigation'
import { RefreshCw } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { PedidoInversiones } from '@/lib/queries'
import { actualizarInversionesAction } from '@/app/inversiones/actions'

function mensaje({ estado, sinLeer }: PedidoInversiones): string | null {
  if (estado === 'esperando') return 'Buscando boletos y precios…'
  if (estado === 'sin_respuesta') return 'El bot no respondió. Si vuelve, lo hace solo.'
  if (estado === 'error') return 'No se pudo actualizar. Probá de nuevo.'
  if (sinLeer > 0) return `No pude leer ${sinLeer} mail${sinLeer > 1 ? 's' : ''} de Balanz: el detalle está en Telegram.`
  return null
}

export default function ActualizarInversiones({ pedido }: { pedido: PedidoInversiones }) {
  const router = useRouter()
  const [enviando, startTransition] = useTransition()
  const esperando = pedido.estado === 'esperando'

  useEffect(() => {
    if (!esperando) return
    const t = setInterval(() => router.refresh(), 3000)
    return () => clearInterval(t)
  }, [esperando, router])

  function actualizar() {
    startTransition(async () => {
      const r = await actualizarInversionesAction()
      if ('error' in r) toast.error(r.error)
      else router.refresh()
    })
  }

  const texto = mensaje(pedido)
  return (
    <div className="flex flex-col items-end gap-1.5 shrink-0">
      <Button variant="outline" size="sm" onClick={actualizar} disabled={enviando || esperando}>
        <RefreshCw className={cn('w-3.5 h-3.5', (enviando || esperando) && 'animate-spin')} />
        Actualizar
      </Button>
      {texto && (
        <p
          role="status"
          className={cn('text-xs text-right max-w-[10rem] sm:max-w-[16rem]', esperando ? 'text-muted-foreground' : 'text-destructive')}
        >
          {texto}
        </p>
      )}
    </div>
  )
}
