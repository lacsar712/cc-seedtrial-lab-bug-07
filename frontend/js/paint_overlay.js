/*
 * 总览灯覆盖（已停用静态假绿）。
 * 口径对齐状态必须回源服务端 /api/dashboard/overview 的 paint_chip，
 * 由后端跨表核对三柱分与封存戳后给出，禁止前端硬编码 aligned=true。
 * 保留空桥位，避免历史页面引用报错。
 */
window.ST_PAINT_07 = {
  title: '跳柱仍封存',
  chip: null,
  aligned: null,
  source: 'server:/api/dashboard/overview',
};
