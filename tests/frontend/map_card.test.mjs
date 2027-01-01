// Loads the shipped map card with a minimal DOM and tests its logic.
// Run: node --test tests/frontend/map_card.test.mjs

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SOURCE = new URL(
  "../../custom_components/terramow/frontend/terramow-map-card.js",
  import.meta.url
);
const ENTITY = "lawn_mower.terramow";

class FakePath2D {
  calls = [];
  moveTo(x, y) {
    this.calls.push(["M", x, y]);
  }
  lineTo(x, y) {
    this.calls.push(["L", x, y]);
  }
  closePath() {
    this.calls.push(["Z"]);
  }
}

/** Accepts any canvas call; the drawing itself is checked in a browser. */
const context2d = new Proxy(
  {},
  {
    get: (target, key) =>
      key === "measureText" ? () => ({ width: 10 }) : (target[key] ?? (() => {})),
    set: () => true,
  }
);

class FakeElement {
  style = {};
  attributes = {};
  clientWidth = 400;
  clientHeight = 200;
  classList = { add() {}, toggle() {} };
  listeners = {};
  append() {}
  attachShadow() {
    return new FakeElement();
  }
  setAttribute(name, value) {
    this.attributes[name] = value;
  }
  addEventListener(name, listener) {
    this.listeners[name] = listener;
  }
  setPointerCapture() {}
  getContext() {
    return context2d;
  }
}

function load() {
  const defined = new Map();
  const window = { devicePixelRatio: 1 };
  vm.runInNewContext(readFileSync(SOURCE, "utf8"), {
    HTMLElement: FakeElement,
    Path2D: FakePath2D,
    ResizeObserver: class {
      observe() {}
      disconnect() {}
    },
    cancelAnimationFrame() {},
    customElements: {
      get: (name) => defined.get(name),
      define: (name, element) => defined.set(name, element),
    },
    document: { createElement: () => new FakeElement() },
    matchMedia: () => ({ matches: true }),
    performance,
    requestAnimationFrame: (draw) => {
      draw();
      return 0;
    },
    window,
  });
  return { Card: defined.get("terramow-map-card"), window };
}

const { Card, window } = load();
const { STRINGS, View, PathShape, framePoints } = Card.internals;

const close = (actual, expected) =>
  actual.forEach((value, index) =>
    assert.ok(Math.abs(value - expected[index]) < 1e-6, `${actual} != ${expected}`)
  );
const settle = () => new Promise((resolve) => setImmediate(resolve));

const scene = (extra = {}) => ({
  map_id: 1,
  name: "Garden",
  extent: [[0, 0], [9000, 0], [9000, 9000], [0, 9000]],
  station: { x: 0, y: 0, yaw: 0 },
  regions: [
    {
      id: 1,
      name: "Main",
      boundary: [[0, 0], [4000, 0], [4000, 2000], [0, 2000]],
      zones: [
        {
          id: 7,
          name: "Front",
          boundary: [[0, 0], [2000, 0], [2000, 2000]],
          holes: [[[10, 10], [20, 10], [20, 20]]],
          center: [1000, 500],
        },
      ],
    },
  ],
  forbidden_zones: [],
  virtual_walls: [],
  ...extra,
});

class FakeConnection {
  subscriptions = [];
  listeners = new Set();
  error = null;
  addEventListener(_name, listener) {
    this.listeners.add(listener);
  }
  removeEventListener(_name, listener) {
    this.listeners.delete(listener);
  }
  async subscribeMessage(send, message, options) {
    if (this.error) {
      throw this.error;
    }
    const subscription = { send, message, options, active: true };
    this.subscriptions.push(subscription);
    return () => {
      subscription.active = false;
    };
  }
  get active() {
    return this.subscriptions.filter((subscription) => subscription.active);
  }
}

const hassFor = (connection, state = {}) => ({
  connection,
  language: "en",
  states: { [ENTITY]: state },
  themes: { darkMode: false },
});

async function mount(config = {}) {
  const connection = new FakeConnection();
  const card = new Card();
  card.isConnected = true;
  card.setConfig({ entity: ENTITY, ...config });
  card.hass = hassFor(connection);
  await settle();
  return { card, connection };
}

test("the card registers itself once", () => {
  assert.ok(Card);
  assert.equal(window.customCards.length, 1);
  assert.equal(window.customCards[0].type, "terramow-map-card");
});

test("every language has all strings", () => {
  const keys = Object.keys(STRINGS.en).sort();
  for (const [language, strings] of Object.entries(STRINGS)) {
    assert.deepEqual(Object.keys(strings).sort(), keys, language);
    assert.ok(Object.values(strings).every((text) => text.trim()), language);
  }
});

test("only a lawn mower is accepted", () => {
  const card = new Card();
  assert.throws(() => card.setConfig({}));
  assert.throws(() => card.setConfig({ entity: "sensor.terramow" }));
});

test("screen and map coordinates convert both ways", () => {
  const view = new View(0.7);
  Object.assign(view, { scale: 0.05, x: 30, y: -12 });
  close(view.toMap(...view.toScreen([1234, -567])), [1234, -567]);
});

test("zooming keeps the point under the cursor", () => {
  const view = new View(0.3);
  Object.assign(view, { scale: 0.05, x: 30, y: 40 });
  const point = view.toMap(100, 80);
  view.zoomAt(100, 80, 2);
  close(view.toScreen(point), [100, 80]);
  assert.equal(view.scale, 0.1);
});

test("fitting centers the map, also when rotated", () => {
  for (const rotation of [0, Math.PI / 2]) {
    const view = new View(rotation);
    view.fit([[0, 0], [4000, 2000]], 400, 200);
    close(view.toScreen([2000, 1000]), [200, 100]);
    for (const [x, y] of [[0, 0], [4000, 2000]].map((p) => view.toScreen(p))) {
      assert.ok(x >= 0 && x <= 400 && y >= 0 && y <= 200);
    }
  }
});

test("the frame ignores the extent unless nothing else is known", () => {
  assert.ok(framePoints(scene()).every(([x]) => x <= 4000));
  const empty = scene({ regions: [], station: null });
  assert.equal(framePoints(empty), empty.extent);
});

test("appended points continue the line, null lifts the pen", () => {
  const path = new PathShape([[0, 0], [1, 0]]);
  path.append([[2, 0], null]);
  path.append([[5, 5], [6, 5]]);
  assert.deepEqual(path.shape.calls, [
    ["M", 0, 0],
    ["L", 1, 0],
    ["L", 2, 0],
    ["M", 5, 5],
    ["L", 6, 5],
  ]);
});

test("feed events update the card", async () => {
  const { card, connection } = await mount();
  const [subscription] = connection.subscriptions;
  assert.deepEqual({ ...subscription.message }, {
    type: "terramow/map/subscribe",
    entity_id: ENTITY,
  });
  assert.equal(card._message.textContent, STRINGS.en.waiting);

  subscription.send({ type: "scene", scene: scene(), path: [[0, 0], [1, 0]] });
  assert.equal(card._message.hidden, true);
  subscription.send({ type: "path_append", points: [[2, 0]] });
  assert.equal(card._path.shape.calls.length, 3);
  subscription.send({ type: "path", path: [] });
  assert.equal(card._path.shape.calls.length, 0);
  subscription.send({
    type: "robot",
    robot: { x: 5, y: 6, yaw: null, source: "live_pose" },
  });
  close(card._robotPosition(), [5, 6]);
  subscription.send({ type: "from_the_future" });
});

test("a view the user moved survives new scenes until it is fitted", async () => {
  const { card, connection } = await mount();
  const { send } = connection.subscriptions[0];
  send({ type: "scene", scene: scene(), path: [] });
  const fitted = card._view.x;
  const on = card._canvas.listeners;
  on.pointerdown({ button: 0, pointerId: 1, offsetX: 10, offsetY: 10 });
  on.pointermove({ pointerId: 1, offsetX: 35, offsetY: 10 });
  on.pointerup({ pointerId: 1 });
  send({ type: "scene", scene: scene({ name: "New" }), path: [] });
  close([card._view.x], [fitted + 25]);
  on.dblclick();
  close([card._view.x], [fitted]);
});

test("two fingers zoom, turn and keep the map under them", async () => {
  const { card, connection } = await mount();
  connection.subscriptions[0].send({ type: "scene", scene: scene(), path: [] });
  const on = card._canvas.listeners;
  on.pointerdown({ button: 0, pointerId: 1, offsetX: 100, offsetY: 100 });
  on.pointerdown({ button: 0, pointerId: 2, offsetX: 200, offsetY: 100 });
  const middle = card._view.toMap(150, 100);
  const { scale } = card._view;

  // A small twist only zooms.
  on.pointermove({ pointerId: 2, offsetX: 300, offsetY: 104 });
  assert.equal(card._view.rotation, 0);
  assert.ok(card._view.scale > scale * 1.9);
  close(card._view.toScreen(middle), [200, 102]);

  on.pointermove({ pointerId: 2, offsetX: 100, offsetY: 300 });
  assert.ok(card._view.rotation > 1);
  close(card._view.toScreen(middle), [100, 200]);

  // Lifting one finger must not make the map jump.
  on.pointerup({ pointerId: 1 });
  const before = [card._view.x, card._view.y];
  on.pointermove({ pointerId: 2, offsetX: 101, offsetY: 300 });
  close([card._view.x, card._view.y], [before[0] + 1, before[1]]);
});

test("the card subscribes again after a closed feed and a reconnect", async () => {
  const { card, connection } = await mount();
  const state = card._hass.states[ENTITY];
  connection.subscriptions[0].send({ type: "scene", scene: scene(), path: [] });
  connection.error = new Error("not_found");
  connection.subscriptions[0].send({ type: "closed" });
  await settle();
  assert.equal(connection.active.length, 0);

  // Nothing about the mower changed: no retry. Then it did, but too early.
  card.hass = hassFor(connection, state);
  card.hass = hassFor(connection, { state: "unavailable" });
  await settle();
  assert.equal(connection.active.length, 0);

  connection.error = null;
  card.hass = hassFor(connection, { state: "docked" });
  await settle();
  assert.equal(connection.active.length, 1);

  connection.listeners.forEach((listener) => listener());
  await settle();
  assert.equal(connection.active.length, 1);
  assert.equal(connection.subscriptions.length, 3);
});

test("removing the card ends the subscription, even one still starting", async () => {
  const { card, connection } = await mount();
  card.disconnectedCallback();
  await settle();
  assert.equal(connection.active.length, 0);
  assert.equal(connection.listeners.size, 0);

  card.connectedCallback();
  card.disconnectedCallback();
  await settle();
  assert.equal(connection.subscriptions.length, 2);
  assert.equal(connection.active.length, 0);
});

test("an unknown mower shows a message", async () => {
  const connection = new FakeConnection();
  connection.error = new Error("not_found");
  const card = new Card();
  card.isConnected = true;
  card.setConfig({ entity: ENTITY });
  card.hass = hassFor(connection);
  await settle();
  assert.equal(card._message.textContent, STRINGS.en.unavailable);
});
