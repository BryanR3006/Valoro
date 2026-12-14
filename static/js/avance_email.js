/*
 * Barra de avance de los envíos de email (manuales y programados).
 *
 * - BarraSuave: mueve una barra de forma pareja hasta el porcentaje nuevo (el
 *   servidor lo da con decimales y la página lo lee cada segundo), con el número
 *   en décimas: "34,2 %". La usa también la barra propia de /config-email.
 * - Arriba de todas las páginas (#enviosEmailCurso, en layouts/adminlte.html):
 *   una barra por cada envío de email que está corriendo (/api/email/envios).
 *   Los que terminan se quedan unos minutos con su resultado; la × los oculta.
 */
(function () {
  'use strict';

  const SIN_ANIMACION = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function formatoPorcentaje(valor) {
    if (valor >= 100) return '100 %';
    return valor.toLocaleString('es-CO', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + ' %';
  }

  // Lo que falta, por el ritmo que lleva: "faltan ~12 min". Sin dato los primeros 30 s o antes del 1 %.
  function textoFalta(segundos, porcentaje) {
    if (!segundos || segundos < 30 || !porcentaje || porcentaje < 1 || porcentaje >= 100) return '';
    const falta = segundos * (100 - porcentaje) / porcentaje;
    if (falta < 60) return 'falta menos de 1 min';
    const min = Math.round(falta / 60);
    if (min < 60) return `faltan ~${min} min`;
    return `faltan ~${Math.floor(min / 60)} h ${String(min % 60).padStart(2, '0')} min`;
  }

  function textoDuracion(segundos) {
    const min = Math.round((segundos || 0) / 60);
    if (min < 1) return 'en menos de 1 min';
    return min < 60 ? `en ${min} min` : `en ${Math.floor(min / 60)} h ${String(min % 60).padStart(2, '0')} min`;
  }

  /*
   * relleno: el div que crece; numero: donde va "34,2 %"; pista: el role=progressbar.
   * ir(porcentaje, ms): llega a ese porcentaje en ms milisegundos, a ritmo parejo.
   */
  function BarraSuave(relleno, numero, pista) {
    let desde = 0, hasta = 0, inicio = 0, duracion = 1, cuadro = null;

    // Qué tanto del tramo va (0-1) según el reloj, no según los cuadros que dé el
    // navegador: con la página ocupada da pocos y la barra igual llega a tiempo.
    function avance() {
      return Math.max(0, Math.min(1, (performance.now() - inicio) / duracion));
    }

    function actual() {
      const k = avance();
      return k >= 1 ? hasta : desde + (hasta - desde) * k;
    }

    function pintar(valor) {
      relleno.style.width = valor + '%';
      if (numero) numero.textContent = formatoPorcentaje(valor);
      if (pista) pista.setAttribute('aria-valuenow', String(Math.round(valor)));
    }

    function paso() {
      pintar(actual());
      cuadro = avance() < 1 ? requestAnimationFrame(paso) : null;
    }

    return {
      ir(porcentaje, ms) {
        const valor = Math.max(0, Math.min(100, Number(porcentaje) || 0));
        const ahora = actual();
        if (cuadro) cancelAnimationFrame(cuadro);
        cuadro = null;
        // Hacia atrás (otro envío), sin animaciones o con la pestaña oculta: de una vez.
        if (SIN_ANIMACION || document.hidden || valor < ahora) {
          desde = hasta = valor;
          pintar(valor);
          return;
        }
        desde = ahora;
        hasta = valor;
        inicio = performance.now();
        duracion = Math.max(1, ms || 1000);
        pintar(desde);
        cuadro = requestAnimationFrame(paso);
      },
      reiniciar() {
        if (cuadro) cancelAnimationFrame(cuadro);
        cuadro = null;
        desde = hasta = 0;
        pintar(0);
      },
    };
  }

  window.BarraSuave = BarraSuave;
  window.textoFaltaEnvio = textoFalta;

  // ==================== ENVÍOS EN CURSO (arriba de las páginas) ====================

  const caja = document.getElementById('enviosEmailCurso');
  if (!caja) return;

  const LEER_CADA_MS = 1000;      // con un envío corriendo
  const LEER_QUIETO_MS = 15000;   // sin envíos: por si arranca uno programado
  const MINUTOS_TERMINADOS = 15;  // los terminados se ven este tiempo
  const CLAVE_OCULTOS = 'envios_email_ocultos';
  const barras = {};              // id -> {el, barra}
  let ocultos = [];
  try { ocultos = JSON.parse(sessionStorage.getItem(CLAVE_OCULTOS)) || []; } catch (e) { ocultos = []; }
  let temporizador = null;

  const TITULO = {
    enviando: ['fa-paper-plane', 'Enviando email'],
    enviado: ['fa-check-circle', 'Email enviado'],
    parcial: ['fa-exclamation-triangle', 'Email enviado en parte'],
    error: ['fa-times-circle', 'Email no enviado'],
    sin_datos: ['fa-inbox', 'Email sin destinatarios'],
  };

  function escapar(texto) {
    const div = document.createElement('div');
    div.textContent = texto === null || texto === undefined ? '' : String(texto);
    return div.innerHTML;
  }

  function miles(n) { return Number(n || 0).toLocaleString('es-CO'); }

  function crear(envio) {
    const el = document.createElement('div');
    el.className = 'avance-email';
    el.innerHTML = `
      <div class="avance-email-cabeza">
        <span class="avance-email-titulo"><i class="fas"></i> <span class="avance-email-nombre"></span>
          <small class="avance-email-origen"></small></span>
        <span class="avance-email-pct">0,0 %</span>
        <button type="button" class="avance-email-cerrar" title="Ocultar" aria-label="Ocultar esta barra">
          <i class="fas fa-times"></i></button>
      </div>
      <div class="avance-email-pista" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
        <div class="avance-email-relleno"></div>
      </div>
      <div class="avance-email-pie">
        <span class="avance-email-texto"></span>
        <span class="avance-email-falta"></span>
      </div>`;
    const pista = el.querySelector('.avance-email-pista');
    pista.setAttribute('aria-label', `Avance del envío de email ${envio.campana || ''}`);
    el.querySelector('.avance-email-cerrar').addEventListener('click', () => {
      ocultos.push(envio.id);
      try { sessionStorage.setItem(CLAVE_OCULTOS, JSON.stringify(ocultos.slice(-50))); } catch (e) { /* sin storage */ }
      el.remove();
      delete barras[envio.id];
      caja.hidden = !Object.keys(barras).length;
    });
    caja.appendChild(el);
    return { el, barra: BarraSuave(el.querySelector('.avance-email-relleno'), el.querySelector('.avance-email-pct'), pista) };
  }

  function pintar(envio) {
    const item = barras[envio.id] || (barras[envio.id] = crear(envio));
    const estado = TITULO[envio.estado] ? envio.estado : 'enviando';
    const porcentaje = Number(envio.porcentaje) || 0;
    const [icono, titulo] = TITULO[estado];
    const el = item.el;
    el.className = `avance-email ${estado}` + (estado === 'enviando' && porcentaje < 0.5 ? ' preparando' : '');
    el.querySelector('.avance-email-titulo .fas').className = `fas ${icono}`;
    el.querySelector('.avance-email-nombre').textContent = `${titulo} · ${envio.campana || 'sin campaña'}`;
    el.querySelector('.avance-email-origen').textContent =
      `${envio.origen === 'programacion' ? 'programación' : 'envío manual'}` +
      (envio.registros ? ` · ${miles(envio.registros)} registros` : '') +
      (envio.lotes > 1 ? ` · ${envio.lotes} lotes` : '');
    const enviados = estado === 'enviando' && envio.enviados ? ` · ${miles(envio.enviados)} ya enviados` : '';
    el.querySelector('.avance-email-texto').innerHTML =
      escapar(estado === 'enviando' ? envio.texto : (envio.message || envio.texto)) + (enviados ? `<small>${enviados}</small>` : '');
    el.querySelector('.avance-email-falta').textContent = estado === 'enviando'
      ? textoFalta(envio.segundos, porcentaje)
      : (envio.segundos ? `terminó ${textoDuracion(envio.segundos)}` : '');
    // Error o sin datos: la barra se queda donde iba; los que salieron, al 100 %.
    item.barra.ir(estado === 'enviado' || estado === 'parcial' ? 100 : porcentaje, LEER_CADA_MS);
  }

  function programar(ms) {
    clearTimeout(temporizador);
    temporizador = setTimeout(leer, ms);
  }

  async function leer() {
    let envios;
    try {
      const resp = await fetch(`/api/email/envios?recientes=${MINUTOS_TERMINADOS}`, { headers: { Accept: 'application/json' } });
      if (!resp.ok) throw new Error(String(resp.status));
      envios = (await resp.json()).items || [];
    } catch (e) {
      programar(LEER_QUIETO_MS);  // sin sesión o la app se reinició: se vuelve a intentar
      return;
    }
    // /config-email ya muestra el suyo con su propia barra (window.envioEmailPropio).
    envios = envios.filter(e => e.id !== window.envioEmailPropio && !ocultos.includes(e.id));
    const vigentes = new Set(envios.map(e => e.id));
    Object.keys(barras).forEach(id => {
      if (!vigentes.has(id)) { barras[id].el.remove(); delete barras[id]; }
    });
    envios.forEach(pintar);
    caja.hidden = !envios.length;
    const corriendo = envios.some(e => e.estado === 'enviando');
    programar(corriendo ? (document.hidden ? 5000 : LEER_CADA_MS) : LEER_QUIETO_MS);
  }

  document.addEventListener('visibilitychange', () => { if (!document.hidden) programar(0); });
  window.leerEnviosEmail = () => programar(0);  // /config-email avisa al empezar uno
  leer();
})();
