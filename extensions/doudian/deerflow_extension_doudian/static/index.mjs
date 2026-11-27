const OVERVIEW = "/workspace/extensions/doudian/overview";

function node(tag, text, attrs = {}) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
  return element;
}

function yesterday() {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date()).map(({type, value}) => [type, value]));
  const today = Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day));
  return new Date(today - 86_400_000).toISOString().slice(0, 10);
}

function select(options, defaultValue, multiple = false) {
  const field = node("select");
  field.multiple = multiple;
  for (const [value, label] of options) field.append(node("option", label, {value}));
  if (defaultValue !== undefined) field.value = defaultValue;
  return field;
}

function field(label, input) {
  const wrapper = node("label");
  wrapper.append(node("span", label), input);
  return wrapper;
}

async function callAction(context, action, data = {}) {
  const result = await context.callBackend(action, data);
  if (!result || typeof result !== "object") throw new Error("服务返回了无法读取的数据");
  if (result.status === "error") {
    const gaps = result.coverage?.missing_ranges?.map(rangeText).join("；");
    throw new Error(gaps ? result.message + "：" + gaps : result.message);
  }
  return result;
}

function rangeText(range) {
  return range.start_date + " 至 " + range.end_date + (range.reason ? " " + range.reason : "");
}


function mountAssistant(root, context) {
  const style = node("link", undefined, {rel: "stylesheet", href: new URL("./styles.css", import.meta.url).href});
  const details = node("a", "数据明细", {class: "assistant-link", href: OVERVIEW});
  const error = node("p", undefined, {class: "status", role: "alert"});
  const retry = node("button", "重试", {type: "button", hidden: ""});
  root.append(style, details, error, retry);

  const call = (action) => callAction(context, action);

  async function initialize() {
    retry.hidden = true;
    error.textContent = "";
    try {
      let result = await call("get_connection");
      if (context.signal.aborted) return;
      if (result.status === "disconnected" && result.source === "mock") {
        await call("begin_connection");
        if (context.signal.aborted) return;
        result = await call("check_connection");
      }
      if (context.signal.aborted) return;
      if (result.status !== "connected") throw new Error("店铺尚未连接");
      context.setConversationReady?.(true);
    } catch (failure) {
      if (context.signal.aborted) return;
      error.textContent = failure?.message || "暂时无法连接店铺";
      retry.hidden = false;
    }
  }

  retry.addEventListener("click", () => void initialize());
  context.setConversationReady?.(false);
  void initialize();
  return {dispose() { root.replaceChildren(); }};
}

function mountWeekly(root, context, params) {
  const style = node("link", undefined, {rel: "stylesheet", href: new URL("./styles.css", import.meta.url).href});
  const page = node("main");
  const header = node("header");
  const heading = node("h1", "店铺销量周报");
  header.append(heading, node("a", "打开抖店助手", {href: "/workspace/extensions/doudian/assistant/chats/new"}),
    node("a", "数据明细", {href: OVERVIEW}));
  const lastDay = yesterday();
  const date = node("input", undefined, {type: "date", name: "weekly", max: lastDay, required: ""});
  date.value = params.get("weekly") || lastDay;
  const form = node("form", undefined, {action: OVERVIEW, method: "get", class: "search"});
  form.append(field("周报结束日期（北京时间）", date), node("button", "查看周报", {type: "submit"}));
  const productIds = params.getAll("product_id");
  for (const productId of productIds) {
    form.append(node("input", undefined, {type: "hidden", name: "product_id", value: productId}));
  }
  const status = node("p", "正在读取周报…", {role: "status", class: "status"});
  const output = node("article");
  page.append(header, form, status, output);
  root.append(style, page);

  function renderSection(section) {
    const panel = node("section", undefined, {class: "report-section"});
    panel.append(node("h2", section.title));
    if (section.columns) {
      const scroll = node("div", undefined, {class: "table-scroll"});
      const table = node("table");
      const head = node("thead");
      const headers = node("tr");
      for (const label of section.columns) headers.append(node("th", label, {scope: "col"}));
      head.append(headers);
      const body = node("tbody");
      for (const row of section.rows) {
        const tr = node("tr");
        for (const value of row) tr.append(node("td", String(value)));
        body.append(tr);
      }
      table.append(head, body);
      scroll.append(table);
      panel.append(scroll);
    } else {
      for (const paragraph of section.paragraphs) panel.append(node("p", paragraph));
    }
    return panel;
  }

  let disposed = false;
  let downloadUrl;
  const request = {end_date: date.value};
  if (productIds.length) request.product_ids = productIds;
  const reportId = params.get("report_id");
  const reportRequest = reportId
    ? callAction(context, "get_weekly_report_snapshot", {report_id: reportId})
    : callAction(context, "get_weekly_sales_report", request);
  void reportRequest.then(report => {
    if (disposed) return;
    heading.textContent = report.title;
    status.textContent = "";
    downloadUrl = URL.createObjectURL(new Blob([report.markdown], {type: "text/markdown;charset=utf-8"}));
    const filePrefix = report.scope?.type === "products" ? "doudian-products-weekly" : "doudian-weekly";
    header.append(node("a", "下载 Markdown", {href: downloadUrl, download: `${filePrefix}-${report.period.end_date}.md`}));
    output.append(...report.sections.map(renderSection));
  }).catch(error => {
    if (!disposed) status.textContent = error.message;
  });
  return {dispose() {
    disposed = true;
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    page.remove();
    style.remove();
  }};
}

function mount(root, context) {
  const params = new URLSearchParams(window.location.search);
  if (params.has("weekly")) return mountWeekly(root, context, params);
  const style = node("link", undefined, {rel: "stylesheet", href: new URL("./styles.css", import.meta.url).href});
  const page = node("main");
  const header = node("header");
  header.append(
    node("span", "模拟数据", {class: "source"}),
    node("a", "打开抖店助手", {href: "/workspace/extensions/doudian/assistant/chats/new"}),
    node("a", "销量周报", {href: `${OVERVIEW}?weekly=`}),
  );
  const connection = node("section", undefined, {class: "connection", "aria-label": "店铺连接"});
  const shop = node("p", "正在检查店铺…", {role: "status"});
  const connect = node("button", "连接样本店铺", {type: "button"});
  connection.append(shop, connect);
  const form = node("form");
  const search = node("input", undefined, {type: "search", placeholder: "输入商品名或编号"});
  const searchButton = node("button", "搜索商品", {type: "button"});
  const moreProducts = node("button", "更多商品", {type: "button", hidden: ""});
  const searchControls = node("div", undefined, {class: "search"});
  searchControls.append(field("搜索商品", search), searchButton, moreProducts);
  const searchStatus = node("p", undefined, {role: "status", class: "search-status"});
  const products = select([], undefined, true);
  products.required = true;
  products.size = 3;
  const lastDay = yesterday();
  const start = node("input", undefined, {type: "date", max: lastDay, required: ""});
  const end = node("input", undefined, {type: "date", max: lastDay, required: ""});
  start.value = end.value = lastDay;
  const granularity = select([["total", "合计"], ["day", "按日"], ["month", "按月"]], "day");
  const breakdown = select([["product", "按商品"], ["sku", "按 SKU"]], "sku");
  const comparison = select([["none", "不对比"], ["previous_equal_period", "上一等长周期"],
    ["previous_calendar_month", "上一自然月"]], "none");
  const fields = node("div", undefined, {class: "fields"});
  fields.append(field("商品", products), field("开始日期（北京时间）", start), field("结束日期", end),
    field("时间分组", granularity), field("商品分组", breakdown), field("对比", comparison));
  const query = node("button", "查询支付件数", {type: "submit", class: "primary"});
  const weekly = node("button", "生成所选商品周报", {type: "button"});
  const actions = node("div", undefined, {class: "search"});
  actions.append(query, weekly);
  const status = node("p", undefined, {role: "status", class: "status"});
  form.append(searchControls, searchStatus, fields, actions);
  const output = node("section", undefined, {"aria-label": "销量分析"});
  page.append(header, connection, form, status, output);
  root.append(style, page);

  let disposed = false;
  let queryVersion = 0;
  let searchVersion = 0;
  let productCursor = null;
  let activeSearch = "";

  const call = (action, data) => callAction(context, action, data);

  function renderConnection(result) {
    if (disposed) return;
    const connected = result.status === "connected";
    const date = result.coverage[0]?.day;
    shop.textContent = connected
      ? result.shop_name + (date ? " · 最近已覆盖 " + date : "")
      : "样本店铺尚未连接";
    connect.textContent = connected ? "同步样本订单" : "连接样本店铺";
    form.hidden = !connected;
  }

  async function loadProducts(append = false) {
    const version = ++searchVersion;
    const queryText = append ? activeSearch : search.value.trim();
    searchStatus.textContent = "";
    try {
      const result = await call("search_products", {query: queryText, cursor: append ? productCursor : null});
      if (disposed || version !== searchVersion) return;
      const selected = [...products.selectedOptions];
      if (!append) products.replaceChildren(...selected);
      const known = new Set([...products.options].map(option => option.value));
      for (const item of result.items) {
        if (!known.has(item.product_id)) {
          products.append(node("option", item.title + " · " + item.product_id + " · " + item.status,
            {value: item.product_id}));
        }
      }
      if (products.options.length === 1) products.selectedIndex = 0;
      productCursor = result.next_cursor;
      activeSearch = queryText;
      moreProducts.hidden = !productCursor;
    } catch (error) {
      if (!disposed && version === searchVersion) searchStatus.textContent = error.message;
    }
  }

  function invalidate() {
    queryVersion++;
    output.replaceChildren();
    status.textContent = "";
  }

  function renderResult(result, version) {
    const overview = node("div", undefined, {class: "summary"});
    const total = node("p", undefined, {class: "total"});
    total.append(node("span", "支付件数"), node("strong", String(result.totals.paid_units)));
    overview.append(total, node("p", rangeText(result.period) + " · Asia/Shanghai"),
      node("p", "数据同步截止 " + (result.coverage.synced_through ?? "未知") + " · " + result.metric_version));
    if (result.comparison) {
      const prior = result.comparison;
      let detail = "对比期数据不完整：" + prior.coverage.missing_ranges.map(rangeText).join("；");
      if (prior.status === "complete") {
        const rate = prior.delta_pct === null ? "" : "（" + prior.delta_pct + "%）";
        detail = "上期 " + prior.paid_units + " 件，变化 " + prior.delta_units + " 件" + rate;
      }
      overview.append(node("p", detail));
    }
    const table = node("table");
    const head = node("thead");
    const headings = node("tr");
    for (const label of ["支付日期", "商品", "规格", "支付件数"]) headings.append(node("th", label, {scope: "col"}));
    head.append(headings);
    const body = node("tbody");
    table.append(head, body);
    const next = node("button", "加载更多", {type: "button"});
    let cursor = null;
    function appendRows(resultPage) {
      for (const row of resultPage.rows) {
        const tr = node("tr");
        const days = row.bucket.start_date === row.bucket.end_date
          ? row.bucket.start_date : rangeText(row.bucket);
        for (const value of [days + (row.bucket.partial ? "（部分月份）" : ""), row.product_label,
          row.sku_label ?? "—", String(row.metrics.paid_units)]) tr.append(node("td", value));
        body.append(tr);
      }
      cursor = resultPage.next_cursor;
      next.hidden = !cursor;
    }
    next.addEventListener("click", async () => {
      next.disabled = true;
      status.textContent = "";
      try {
        const more = await call("get_analysis_result", {result_id: result.result_id, cursor});
        if (!disposed && version === queryVersion) appendRows(more);
      } catch (error) {
        if (!disposed && version === queryVersion) status.textContent = error.message;
      } finally {
        next.disabled = false;
      }
    });
    appendRows(result);
    const scroll = node("div", undefined, {class: "table-scroll"});
    scroll.append(table);
    output.replaceChildren(node("h2", "销量分析"), overview, scroll, next);
  }

  form.hidden = true;
  form.addEventListener("change", invalidate);
  weekly.addEventListener("click", () => {
    if (!products.reportValidity() || !end.reportValidity()) return;
    if (products.selectedOptions.length > 20) {
      status.textContent = "一份周报最多可选择 20 个商品";
      return;
    }
    const reportParams = new URLSearchParams({weekly: end.value});
    for (const option of products.selectedOptions) reportParams.append("product_id", option.value);
    window.location.assign(`${OVERVIEW}?${reportParams}`);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    invalidate();
    const version = queryVersion;
    status.textContent = "正在查询…";
    try {
      const result = await call("analyze_sales", {
        product_ids: [...products.selectedOptions].map(option => option.value),
        start_date: start.value, end_date: end.value, granularity: granularity.value,
        breakdown: breakdown.value, metrics: ["paid_units"], comparison: comparison.value,
      });
      if (disposed || version !== queryVersion) return;
      const first = await call("get_analysis_result", {result_id: result.result_id});
      if (disposed || version !== queryVersion) return;
      renderResult(first, version);
      status.textContent = "";
    } catch (error) {
      if (!disposed && version === queryVersion) status.textContent = error.message;
    }
  });
  searchButton.addEventListener("click", () => void loadProducts());
  moreProducts.addEventListener("click", () => void loadProducts(true));
  search.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      void loadProducts();
    }
  });
  connect.addEventListener("click", async () => {
    connect.disabled = true;
    invalidate();
    try {
      await call("begin_connection");
      const result = await call("check_connection");
      renderConnection(result);
      if (!disposed) await loadProducts();
    } catch (error) {
      if (!disposed) status.textContent = error.message;
    } finally {
      connect.disabled = false;
    }
  });
  const resultId = params.get("result");
  if (resultId) {
    const version = queryVersion;
    status.textContent = "正在读取查询结果…";
    void call("get_analysis_result", {result_id: resultId}).then(result => {
      if (disposed || version !== queryVersion) return;
      renderResult(result, version);
      status.textContent = "";
    }).catch(error => {
      if (!disposed && version === queryVersion) status.textContent = error.message;
    });
  }
  connect.disabled = true;
  void call("get_connection").then(async result => {
    if (disposed) return;
    renderConnection(result);
    if (result.status === "connected") await loadProducts();
  }).catch(error => {
    if (!disposed) shop.textContent = error.message;
  }).finally(() => { connect.disabled = false; });

  return {dispose() { disposed = true; page.remove(); style.remove(); }};
}

export default {
  apiVersion: 1,
  module: "doudian.v1",
  surfaces: [
    {
      id: "assistant", slot: "conversation", title: "抖店助手",
      navigation: {label: "Doudian Assistant", labelZh: "抖店助手"},
      mount: mountAssistant,
    },
    {id: "overview", slot: "page", title: "抖店数据明细", mount},
  ],
};
