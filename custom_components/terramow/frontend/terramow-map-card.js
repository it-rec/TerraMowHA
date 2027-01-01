/**
 * TerraMow map card: a live vector map of the lawn.
 *
 *   type: custom:terramow-map-card
 *   entity: lawn_mower.terramow
 *   height: 420    # optional, px
 *   rotation: 0    # optional, degrees clockwise
 *
 * Data comes from the terramow/map/subscribe WebSocket command, described in
 * docs/en/developers/map_card.md. The integration serves and registers this
 * file as a classic script; it has no imports, exports or build step. The
 * function scope keeps its names out of the page's global scope.
 */
(() => {
  "use strict";

  const CARD_TAG = "terramow-map-card";
  const MIN_SCALE = 1e-4; // px per mm
  const MAX_SCALE = 10;
  const FIT_FRACTION = 0.92;
  const TWIST_DEADZONE = 0.12; // rad; a pinch rarely keeps the exact angle
  const GLIDE_MS = 400;
  const DEFAULT_HEIGHT = 420;

  // Every language has exactly the keys of English; the tests check that.
  const STRINGS = {
    cs: { map: "Mapa sekačky", waiting: "Čekání na mapu…", unavailable: "Mapa není k dispozici", fit: "Přizpůsobit zobrazení mapy" },
    da: { map: "Plæneklipperens kort", waiting: "Venter på kortet…", unavailable: "Kortet er ikke tilgængeligt", fit: "Tilpas kortet til visningen" },
    de: { map: "Karte des Mähers", waiting: "Warte auf die Karte…", unavailable: "Karte nicht verfügbar", fit: "Karte einpassen" },
    en: { map: "Mower map", waiting: "Waiting for the map…", unavailable: "Map not available", fit: "Fit map to view" },
    es: { map: "Mapa del cortacésped", waiting: "Esperando el mapa…", unavailable: "Mapa no disponible", fit: "Ajustar el mapa a la vista" },
    fi: { map: "Ruohonleikkurin kartta", waiting: "Odotetaan karttaa…", unavailable: "Kartta ei ole saatavilla", fit: "Sovita kartta näkymään" },
    fr: { map: "Carte de la tondeuse", waiting: "En attente de la carte…", unavailable: "Carte non disponible", fit: "Ajuster la carte à la vue" },
    hr: { map: "Karta kosilice", waiting: "Čekanje karte…", unavailable: "Karta nije dostupna", fit: "Prilagodi kartu prikazu" },
    hu: { map: "A fűnyíró térképe", waiting: "Várakozás a térképre…", unavailable: "A térkép nem érhető el", fit: "Térkép igazítása a nézethez" },
    it: { map: "Mappa del tosaerba", waiting: "In attesa della mappa…", unavailable: "Mappa non disponibile", fit: "Adatta la mappa alla vista" },
    lt: { map: "Vejapjovės žemėlapis", waiting: "Laukiama žemėlapio…", unavailable: "Žemėlapis nepasiekiamas", fit: "Pritaikyti žemėlapį prie rodinio" },
    nl: { map: "Kaart van de maaier", waiting: "Wachten op de kaart…", unavailable: "Kaart niet beschikbaar", fit: "Kaart passend maken" },
    nn: { map: "Kart for klipparen", waiting: "Ventar på kartet…", unavailable: "Kartet er ikkje tilgjengeleg", fit: "Tilpass kartet til visinga" },
    pl: { map: "Mapa kosiarki", waiting: "Oczekiwanie na mapę…", unavailable: "Mapa niedostępna", fit: "Dopasuj mapę do widoku" },
    sk: { map: "Mapa kosačky", waiting: "Čaká sa na mapu…", unavailable: "Mapa nie je k dispozícii", fit: "Prispôsobiť mapu zobrazeniu" },
    sl: { map: "Zemljevid kosilnice", waiting: "Čakanje na zemljevid…", unavailable: "Zemljevid ni na voljo", fit: "Prilagodi zemljevid pogledu" },
    sv: { map: "Gräsklipparens karta", waiting: "Väntar på kartan…", unavailable: "Kartan är inte tillgänglig", fit: "Anpassa kartan till vyn" },
    "zh-Hans": { map: "割草机地图", waiting: "正在等待地图…", unavailable: "地图不可用", fit: "地图适应视图" },
  };

  const PALETTE = {
    light: {
      background: "#f2f7f0",
      lawn: "#cde8c4",
      lawnEdge: "#7cb56f",
      zone: "rgba(70,140,60,0.07)",
      zoneEdge: "rgba(70,130,60,0.5)",
      forbidden: "rgba(220,60,60,0.22)",
      forbiddenEdge: "#cc3333",
      path: "#0288d1",
      station: "#f9a825",
      robot: "#f57f17",
      outline: "rgba(255,255,255,0.85)",
      text: "#2c3e2a",
    },
    dark: {
      background: "#151a17",
      lawn: "#24402c",
      lawnEdge: "#4e7a58",
      zone: "rgba(120,190,120,0.10)",
      zoneEdge: "rgba(150,210,150,0.55)",
      forbidden: "rgba(230,80,80,0.30)",
      forbiddenEdge: "#ee6666",
      path: "#7fd4ff",
      station: "#ffca28",
      robot: "#ffd54f",
      outline: "rgba(0,0,0,0.55)",
      text: "#dcebd9",
    },
  };

  const STYLE = `
    :host { display: block; height: 100%; }
    ha-card { height: 100%; overflow: hidden; }
    .wrap { position: relative; }
    canvas {
      display: block; width: 100%; height: 100%;
      cursor: grab; touch-action: none;
    }
    canvas.dragging { cursor: grabbing; }
    canvas:focus { outline: none; }
    canvas:focus-visible {
      outline: 2px solid var(--primary-color, #03a9f4); outline-offset: -3px;
    }
    .message {
      position: absolute; inset: 0; display: flex; padding: 16px;
      align-items: center; justify-content: center; text-align: center;
      pointer-events: none; color: var(--secondary-text-color, #727272);
    }
    .message[hidden] { display: none; }
    button {
      position: absolute; right: 8px; top: 8px; width: 40px; height: 40px;
      display: flex; align-items: center; justify-content: center;
      border: 1px solid var(--divider-color, rgba(0,0,0,.12));
      border-radius: 50%; padding: 0; cursor: pointer;
      background: var(--card-background-color, #fff);
      color: var(--primary-text-color, #212121);
    }
    button:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); }
    button svg { width: 20px; height: 20px; fill: currentColor; }
  `;
  const FIT_ICON =
    "M5,5H10V7H7V10H5V5M14,5H19V10H17V7H14V5M17,14H19V19H14V17H17V14M10,17V19H5V14H7V17H10Z";

  function translate(hass, key) {
    const language = (hass && hass.language) || "en";
    const strings =
      STRINGS[language] ||
      STRINGS[language.startsWith("zh") ? "zh-Hans" : language.split("-")[0]] ||
      STRINGS.en;
    return strings[key];
  }

  /**
   * Where the map sits on the screen: screen = scale * R(rotation) * map + (x, y).
   * Both have y pointing down, as in the integration's map camera.
   */
  class View {
    constructor(rotation = 0) {
      this.scale = 1;
      this.rotation = rotation;
      this.x = 0;
      this.y = 0;
    }

    toMap(sx, sy) {
      const cos = Math.cos(this.rotation);
      const sin = Math.sin(this.rotation);
      const x = (sx - this.x) / this.scale;
      const y = (sy - this.y) / this.scale;
      return [x * cos + y * sin, y * cos - x * sin];
    }

    toScreen([mx, my]) {
      const cos = Math.cos(this.rotation);
      const sin = Math.sin(this.rotation);
      return [
        (mx * cos - my * sin) * this.scale + this.x,
        (mx * sin + my * cos) * this.scale + this.y,
      ];
    }

    /** Set scale and rotation so that a map point appears at a screen point. */
    pin(mapPoint, sx, sy, scale, rotation) {
      this.scale = Math.min(Math.max(scale, MIN_SCALE), MAX_SCALE);
      this.rotation = rotation;
      const [x, y] = this.toScreen(mapPoint);
      this.x += sx - x;
      this.y += sy - y;
    }

    zoomAt(sx, sy, factor) {
      this.pin(this.toMap(sx, sy), sx, sy, this.scale * factor, this.rotation);
    }

    /** Frame the points in a width x height area, keeping the rotation. */
    fit(points, width, height) {
      const cos = Math.cos(this.rotation);
      const sin = Math.sin(this.rotation);
      let minX = Infinity;
      let minY = Infinity;
      let maxX = -Infinity;
      let maxY = -Infinity;
      for (const [mx, my] of points) {
        const x = mx * cos - my * sin;
        const y = mx * sin + my * cos;
        minX = Math.min(minX, x);
        maxX = Math.max(maxX, x);
        minY = Math.min(minY, y);
        maxY = Math.max(maxY, y);
      }
      const scale = Math.min(
        width / Math.max(maxX - minX, 1),
        height / Math.max(maxY - minY, 1)
      );
      this.scale = Math.min(scale * FIT_FRACTION, MAX_SCALE);
      this.x = (width - (minX + maxX) * this.scale) / 2;
      this.y = (height - (minY + maxY) * this.scale) / 2;
    }
  }

  /** The mowing path as one Path2D that grows with each appended point. */
  class PathShape {
    constructor(points) {
      this.shape = new Path2D();
      this.penDown = false;
      this.append(points);
    }

    append(points) {
      for (const point of points) {
        if (point === null) {
          this.penDown = false; // the mower did not mow in between
        } else if (this.penDown) {
          this.shape.lineTo(point[0], point[1]);
        } else {
          this.shape.moveTo(point[0], point[1]);
          this.penDown = true;
        }
      }
    }
  }

  /** Setting a canvas size clears it, so only do it when needed. */
  function resizeCanvas(canvas, width, height) {
    const [w, h] = [Math.round(width), Math.round(height)];
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
  }

  function addLine(shape, points, close) {
    points.forEach(([x, y], index) =>
      index ? shape.lineTo(x, y) : shape.moveTo(x, y)
    );
    if (close && points.length) {
      shape.closePath();
    }
  }

  function lineShape(lines, close) {
    const shape = new Path2D();
    lines.forEach((points) => addLine(shape, points, close));
    return shape;
  }

  /** The points to frame: what is drawn, or the map's extent if nothing is. */
  function framePoints(scene) {
    const zones = scene.regions.flatMap((region) => region.zones);
    const points = [
      ...scene.regions.map((region) => region.boundary),
      ...zones.map((zone) => zone.boundary),
      ...scene.forbidden_zones,
      ...scene.virtual_walls,
    ].flat();
    if (scene.station) {
      points.push([scene.station.x, scene.station.y]);
    }
    return points.length > 1 ? points : scene.extent;
  }

  class TerraMowMapCard extends HTMLElement {
    constructor() {
      super();
      this._config = null;
      this._hass = null;
      this._scene = null;
      this._shapes = null;
      this._path = null;
      this._base = null; // canvas with everything but the markers
      this._baseKey = "";
      this._revision = 0; // counts scene and path changes
      this._robot = null;
      this._glide = null;
      this._view = new View();
      this._autoFit = true; // until the user moves the map
      this._pointers = new Map();
      this._pinch = null;
      this._frame = 0;
      // Subscription. The attempt number tells a late answer from a current one.
      this._attempt = 0;
      this._unsubscribe = null;
      this._subscribed = false;
      this._failedState = undefined;
      this._connection = null;
      this._onReady = () => this._subscribe();
    }

    /* ------------------------------------------------ Home Assistant API */

    setConfig(config) {
      if (!config || !String(config.entity || "").startsWith("lawn_mower.")) {
        throw new Error("Set entity to your TerraMow lawn mower");
      }
      const entityChanged = this._config && this._config.entity !== config.entity;
      this._config = config;
      this._build();
      this._applyHeight();
      this._view.rotation = ((Number(config.rotation) || 0) * Math.PI) / 180;
      this._autoFit = true;
      if (entityChanged) {
        this._scene = null;
        this._path = null;
        this._robot = null;
        this._subscribe();
      }
      this._fitIfAuto();
      this._update();
    }

    set hass(hass) {
      const previous = this._hass;
      this._hass = hass;
      if (!this._config) {
        return;
      }
      const dark = (value) => Boolean(value && value.themes && value.themes.darkMode);
      if (
        !previous ||
        previous.language !== hass.language ||
        dark(previous) !== dark(hass)
      ) {
        this._update();
      }
      if (!previous || previous.connection !== hass.connection) {
        this._subscribe();
      } else if (
        !this._subscribed &&
        this._failedState !== hass.states[this._config.entity]
      ) {
        // The mower was not loaded; its entity changed, so try again.
        this._subscribe();
      }
    }

    /** Set by Home Assistant; "grid" means the dashboard decides the height. */
    set layout(layout) {
      this._layout = layout;
      this._applyHeight();
    }

    getCardSize() {
      return Math.ceil(((this._config && this._config.height) || DEFAULT_HEIGHT) / 50);
    }

    getGridOptions() {
      return { columns: 12, rows: 8, min_columns: 6, min_rows: 4 };
    }

    static getStubConfig(hass) {
      const mowers = Object.keys(hass.states).filter((id) =>
        id.startsWith("lawn_mower.")
      );
      const platform = (id) => ((hass.entities || {})[id] || {}).platform;
      return {
        entity: mowers.find((id) => platform(id) === "terramow") || mowers[0] || "",
      };
    }

    static getConfigForm() {
      return {
        schema: [
          {
            name: "entity",
            required: true,
            selector: {
              entity: { filter: { domain: "lawn_mower", integration: "terramow" } },
            },
          },
          {
            name: "height",
            selector: { number: { min: 150, max: 1200, step: 10, mode: "box", unit_of_measurement: "px" } },
          },
          {
            name: "rotation",
            selector: { number: { min: 0, max: 359, step: 1, mode: "box", unit_of_measurement: "°" } },
          },
        ],
      };
    }

    connectedCallback() {
      if (this._resizeObserver) {
        this._resizeObserver.observe(this._wrap);
      }
      this._subscribe();
    }

    disconnectedCallback() {
      if (this._resizeObserver) {
        this._resizeObserver.disconnect();
      }
      this._endSubscription();
      this._watchConnection(null);
      cancelAnimationFrame(this._frame);
      this._frame = 0;
      this._pointers.clear();
      this._pinch = null;
    }

    /* ------------------------------------------------------- subscription */

    _watchConnection(connection) {
      if (this._connection === connection) {
        return;
      }
      if (this._connection) {
        this._connection.removeEventListener("ready", this._onReady);
      }
      this._connection = connection;
      if (connection) {
        connection.addEventListener("ready", this._onReady);
      }
    }

    _endSubscription() {
      this._attempt += 1;
      this._subscribed = false;
      const unsubscribe = this._unsubscribe;
      this._unsubscribe = null;
      if (unsubscribe) {
        // Fails if the connection or the subscription is already gone.
        Promise.resolve().then(unsubscribe).catch(() => {});
      }
    }

    async _subscribe() {
      if (!this._hass || !this._config || !this.isConnected) {
        return;
      }
      this._endSubscription();
      const attempt = this._attempt;
      const { connection } = this._hass;
      this._subscribed = true;
      this._watchConnection(connection);
      this._update();
      try {
        // The automatic resubscribe would give up for good if the integration
        // is not loaded yet after a restart, so "ready" is handled here.
        const unsubscribe = await connection.subscribeMessage(
          (event) => {
            if (attempt === this._attempt) {
              this._onEvent(event);
            }
          },
          { type: "terramow/map/subscribe", entity_id: this._config.entity },
          { resubscribe: false }
        );
        if (attempt === this._attempt) {
          this._unsubscribe = unsubscribe;
        } else {
          Promise.resolve().then(unsubscribe).catch(() => {});
        }
      } catch {
        if (attempt === this._attempt) {
          this._lose();
        }
      }
    }

    /** No feed right now; the next change of the entity tries again. */
    _lose() {
      this._subscribed = false;
      this._failedState = this._hass.states[this._config.entity];
      this._robot = null;
      this._glide = null;
      this._update();
    }

    _onEvent(event) {
      if (event.type !== "robot") {
        this._revision += 1;
      }
      switch (event.type) {
        case "scene":
          this._scene = event.scene;
          this._shapes = null;
          this._path = new PathShape(event.path);
          this._fitIfAuto();
          break;
        case "path":
          this._path = new PathShape(event.path);
          break;
        case "path_append":
          this._path.append(event.points);
          break;
        case "robot":
          this._setRobot(event.robot);
          break;
        case "closed":
          this._endSubscription();
          this._lose();
          return;
        default:
          return; // from a newer integration
      }
      this._update();
    }

    _setRobot(robot) {
      const from = this._robotPosition();
      this._robot = robot;
      this._glide =
        robot && from && !matchMedia("(prefers-reduced-motion: reduce)").matches
          ? { from, start: performance.now() }
          : null;
    }

    /** The marker's position, easing from the last pose to the new one. */
    _robotPosition() {
      if (!this._robot) {
        return null;
      }
      const { x, y } = this._robot;
      if (!this._glide) {
        return [x, y];
      }
      const { from, start } = this._glide;
      const t = Math.min((performance.now() - start) / GLIDE_MS, 1);
      if (t === 1) {
        this._glide = null;
      }
      const eased = t * (2 - t);
      return [from[0] + (x - from[0]) * eased, from[1] + (y - from[1]) * eased];
    }

    /* ---------------------------------------------------------------- DOM */

    _build() {
      if (this._wrap) {
        return;
      }
      const root = this.attachShadow({ mode: "open" });
      const style = document.createElement("style");
      style.textContent = STYLE;
      const card = document.createElement("ha-card");
      this._wrap = document.createElement("div");
      this._wrap.className = "wrap";
      this._canvas = document.createElement("canvas");
      this._canvas.tabIndex = 0;
      this._canvas.setAttribute("role", "img");
      this._message = document.createElement("div");
      this._message.className = "message";
      this._message.setAttribute("role", "status");
      this._fitButton = document.createElement("button");
      this._fitButton.type = "button";
      this._fitButton.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${FIT_ICON}"/></svg>`;
      this._fitButton.addEventListener("click", () => this._fit());
      this._wrap.append(this._canvas, this._message, this._fitButton);
      card.append(this._wrap);
      root.append(style, card);
      this._bindGestures();
      this._resizeObserver = new ResizeObserver(() => {
        this._fitIfAuto();
        this._draw(); // at once; a resized canvas is blank
      });
      if (this.isConnected) {
        this._resizeObserver.observe(this._wrap);
      }
    }

    _applyHeight() {
      if (this._wrap) {
        const height = Number(this._config.height) || DEFAULT_HEIGHT;
        this._wrap.style.height = this._layout === "grid" ? "100%" : `${height}px`;
      }
    }

    /** Refresh the texts and schedule a drawing. */
    _update() {
      if (!this._wrap) {
        return;
      }
      const name = this._scene && this._scene.name;
      const label = translate(this._hass, "map");
      this._canvas.setAttribute("aria-label", name ? `${label}: ${name}` : label);
      this._message.hidden = Boolean(this._scene);
      this._message.textContent = this._scene
        ? ""
        : translate(this._hass, this._subscribed ? "waiting" : "unavailable");
      const fit = translate(this._hass, "fit");
      this._fitButton.title = fit;
      this._fitButton.setAttribute("aria-label", fit);
      this._requestDraw();
    }

    /* ----------------------------------------------------------- gestures */

    _bindGestures() {
      const canvas = this._canvas;
      const position = (event) => [event.offsetX, event.offsetY];
      canvas.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || this._pointers.size === 2) {
          return;
        }
        canvas.setPointerCapture(event.pointerId);
        this._pointers.set(event.pointerId, position(event));
        canvas.classList.add("dragging");
        this._startPinch();
      });
      canvas.addEventListener("pointermove", (event) => {
        const previous = this._pointers.get(event.pointerId);
        if (!previous || !this._scene) {
          return;
        }
        const current = position(event);
        this._pointers.set(event.pointerId, current);
        if (this._pointers.size === 2) {
          this._movePinch();
        } else if (event.shiftKey) {
          this._rotateAround(previous, current);
        } else {
          this._view.x += current[0] - previous[0];
          this._view.y += current[1] - previous[1];
        }
        this._moved();
      });
      const end = (event) => {
        this._pointers.delete(event.pointerId);
        this._pinch = null;
        canvas.classList.toggle("dragging", this._pointers.size > 0);
      };
      canvas.addEventListener("pointerup", end);
      canvas.addEventListener("pointercancel", end);
      canvas.addEventListener(
        "wheel",
        (event) => {
          event.preventDefault();
          // Firefox reports lines instead of pixels for a mouse wheel.
          const delta = event.deltaMode === 1 ? event.deltaY * 33 : event.deltaY;
          this._zoomAt(position(event), Math.exp(-delta * 0.0015));
        },
        { passive: false }
      );
      canvas.addEventListener("dblclick", () => this._fit());
      canvas.addEventListener("keydown", (event) => this._onKey(event));
    }

    _startPinch() {
      if (this._pointers.size !== 2 || !this._scene) {
        return;
      }
      const [a, b] = this._pointers.values();
      this._pinch = {
        anchor: this._view.toMap((a[0] + b[0]) / 2, (a[1] + b[1]) / 2),
        distance: Math.max(Math.hypot(a[0] - b[0], a[1] - b[1]), 1),
        angle: Math.atan2(b[1] - a[1], b[0] - a[0]),
        scale: this._view.scale,
        rotation: this._view.rotation,
        slack: null, // the twist that was needed to start rotating
      };
    }

    /** Keep the map under both fingers while they move, spread and twist. */
    _movePinch() {
      if (!this._pinch) {
        this._startPinch();
      }
      const pinch = this._pinch;
      const [a, b] = this._pointers.values();
      const turned = Math.atan2(b[1] - a[1], b[0] - a[0]) - pinch.angle;
      const twist = Math.atan2(Math.sin(turned), Math.cos(turned));
      if (pinch.slack === null && Math.abs(twist) > TWIST_DEADZONE) {
        pinch.slack = Math.sign(twist) * TWIST_DEADZONE;
      }
      this._view.pin(
        pinch.anchor,
        (a[0] + b[0]) / 2,
        (a[1] + b[1]) / 2,
        (pinch.scale * Math.hypot(a[0] - b[0], a[1] - b[1])) / pinch.distance,
        pinch.slack === null ? pinch.rotation : pinch.rotation + twist - pinch.slack
      );
    }

    /** Shift and drag turns the map around the middle of the card. */
    _rotateAround(previous, current) {
      const [cx, cy] = [this._wrap.clientWidth / 2, this._wrap.clientHeight / 2];
      const angle = ([x, y]) => Math.atan2(y - cy, x - cx);
      this._view.pin(
        this._view.toMap(cx, cy),
        cx,
        cy,
        this._view.scale,
        this._view.rotation + angle(current) - angle(previous)
      );
    }

    _zoomAt([x, y], factor) {
      if (this._scene) {
        this._view.zoomAt(x, y, factor);
        this._moved();
      }
    }

    _onKey(event) {
      const steps = {
        ArrowLeft: [40, 0],
        ArrowRight: [-40, 0],
        ArrowUp: [0, 40],
        ArrowDown: [0, -40],
      };
      const center = [this._wrap.clientWidth / 2, this._wrap.clientHeight / 2];
      if (!this._scene || event.ctrlKey || event.metaKey || event.altKey) {
        return;
      }
      if (steps[event.key]) {
        this._view.x += steps[event.key][0];
        this._view.y += steps[event.key][1];
        this._moved();
      } else if (event.key === "+" || event.key === "=") {
        this._zoomAt(center, 1.25);
      } else if (event.key === "-") {
        this._zoomAt(center, 0.8);
      } else if (event.key === "0") {
        this._fit();
      } else {
        return;
      }
      event.preventDefault();
    }

    _moved() {
      this._autoFit = false;
      this._requestDraw();
    }

    /** Frame the whole map at the configured rotation. */
    _fit() {
      this._view.rotation = ((Number(this._config.rotation) || 0) * Math.PI) / 180;
      this._autoFit = true;
      this._fitIfAuto();
      this._requestDraw();
    }

    _fitIfAuto() {
      if (!this._autoFit || !this._scene || !this._wrap) {
        return;
      }
      const points = framePoints(this._scene);
      const { clientWidth, clientHeight } = this._wrap;
      if (points.length && clientWidth && clientHeight) {
        this._view.fit(points, clientWidth, clientHeight);
      }
    }

    /* ------------------------------------------------------------ drawing */

    _requestDraw() {
      if (!this._frame && this.isConnected) {
        this._frame = requestAnimationFrame(() => {
          this._frame = 0;
          this._draw();
        });
      }
    }

    _buildShapes(scene) {
      const zones = scene.regions.flatMap((region) => region.zones);
      return {
        lawn: lineShape(scene.regions.map((region) => region.boundary), true),
        zones: lineShape(zones.map((zone) => zone.boundary), true),
        holes: lineShape(zones.flatMap((zone) => zone.holes), true),
        forbidden: lineShape(scene.forbidden_zones, true),
        walls: lineShape(scene.virtual_walls, false),
        labels: zones.filter((zone) => zone.name && zone.center && zone.boundary.length),
      };
    }

    _draw() {
      const ratio = window.devicePixelRatio || 1;
      const width = this._wrap.clientWidth;
      const height = this._wrap.clientHeight;
      if (!width || !height) {
        return;
      }
      const dark = Boolean(this._hass && this._hass.themes && this._hass.themes.darkMode);
      const colors = PALETTE[dark ? "dark" : "light"];
      const canvas = this._canvas;
      resizeCanvas(canvas, width * ratio, height * ratio);
      const ctx = canvas.getContext("2d");
      if (!this._scene) {
        ctx.fillStyle = colors.background;
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        return;
      }

      // The mower moves far more often than the map or the view changes, and a
      // long path is slow to draw. So the map is drawn once and then copied.
      const { x, y, scale, rotation } = this._view;
      const key = [x, y, scale, rotation, width, height, ratio, dark, this._revision].join();
      if (this._baseKey !== key) {
        this._base = this._base || document.createElement("canvas");
        resizeCanvas(this._base, canvas.width, canvas.height);
        this._drawBase(this._base.getContext("2d"), ratio, width, height, colors);
        this._baseKey = key;
      }
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.drawImage(this._base, 0, 0);
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);

      if (this._scene.station) {
        this._drawStation(ctx, this._scene.station, colors);
      }
      const robot = this._robotPosition();
      if (robot) {
        this._drawRobot(ctx, robot, colors);
      }
      if (this._glide) {
        this._requestDraw();
      }
    }

    /** Draw the map, the path and the labels. */
    _drawBase(ctx, ratio, width, height, colors) {
      if (!this._shapes) {
        this._shapes = this._buildShapes(this._scene);
      }
      const shapes = this._shapes;
      const { x, y, scale, rotation } = this._view;
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      ctx.fillStyle = colors.background;
      ctx.fillRect(0, 0, width, height);
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.save();
      ctx.translate(x, y);
      ctx.scale(scale, scale);
      ctx.rotate(rotation);
      const paint = (shape, fill, stroke, lineWidth) => {
        if (fill) {
          ctx.fillStyle = fill;
          ctx.fill(shape);
        }
        ctx.strokeStyle = stroke;
        ctx.lineWidth = lineWidth / scale; // screen pixels at every zoom level
        ctx.stroke(shape);
      };
      paint(shapes.lawn, colors.lawn, colors.lawnEdge, 2);
      paint(shapes.zones, colors.zone, colors.zoneEdge, 1);
      paint(shapes.holes, colors.background, colors.zoneEdge, 1);
      paint(this._path.shape, null, colors.path, 1.5);
      paint(shapes.forbidden, colors.forbidden, colors.forbiddenEdge, 1.5);
      paint(shapes.walls, null, colors.forbiddenEdge, 2.5);
      ctx.restore();
      this._drawLabels(ctx, shapes.labels, colors);
    }

    _drawLabels(ctx, zones, colors) {
      ctx.font = "500 12px Roboto, Noto, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.lineWidth = 3;
      ctx.strokeStyle = colors.outline;
      ctx.fillStyle = colors.text;
      for (const zone of zones) {
        const xs = zone.boundary.map((point) => this._view.toScreen(point)[0]);
        const available = Math.max(...xs) - Math.min(...xs);
        if (ctx.measureText(zone.name).width < available) {
          const [x, y] = this._view.toScreen(zone.center);
          ctx.strokeText(zone.name, x, y);
          ctx.fillText(zone.name, x, y);
        }
      }
    }

    /** A house, at least 18 px and 400 mm wide. */
    _drawStation(ctx, station, colors) {
      const [x, y] = this._view.toScreen([station.x, station.y]);
      const size = Math.max(18, 400 * this._view.scale);
      ctx.save();
      ctx.translate(x, y);
      ctx.scale(size, size);
      ctx.beginPath();
      addLine(
        ctx,
        [[0, -0.5], [0.5, 0], [0.33, 0], [0.33, 0.45], [-0.33, 0.45], [-0.33, 0], [-0.5, 0]],
        true
      );
      ctx.fillStyle = colors.station;
      ctx.fill();
      ctx.strokeStyle = colors.outline;
      ctx.lineWidth = 0.08;
      ctx.stroke();
      ctx.restore();
    }

    /** A disc with an arrow pointing where the mower is heading. */
    _drawRobot(ctx, point, colors) {
      const { yaw, source } = this._robot;
      const [x, y] = this._view.toScreen(point);
      const size = Math.max(18, 400 * this._view.scale);
      ctx.save();
      ctx.translate(x, y);
      ctx.scale(size, size);
      ctx.globalAlpha = source === "dock_fallback" ? 0.6 : 1;
      ctx.beginPath();
      ctx.arc(0, 0, 0.5, 0, Math.PI * 2);
      ctx.fillStyle = colors.robot;
      ctx.fill();
      ctx.strokeStyle = colors.background;
      ctx.lineWidth = 0.08;
      ctx.stroke();
      if (yaw !== null) {
        ctx.rotate(yaw + this._view.rotation);
        ctx.beginPath();
        addLine(ctx, [[0.4, 0], [-0.26, 0.26], [-0.12, 0], [-0.26, -0.26]], true);
        ctx.fillStyle = colors.background;
        ctx.fill();
      }
      ctx.restore();
    }
  }

  // For the tests; the card itself uses these directly.
  TerraMowMapCard.internals = { STRINGS, View, PathShape, framePoints };

  if (!customElements.get(CARD_TAG)) {
    customElements.define(CARD_TAG, TerraMowMapCard);
    window.customCards = window.customCards || [];
    window.customCards.push({
      type: CARD_TAG,
      name: "TerraMow Map Card",
      description: "Live map of your TerraMow lawn mower",
      documentationURL: "https://github.com/TerraMow/TerraMowHA#map-card",
    });
  }
})();
