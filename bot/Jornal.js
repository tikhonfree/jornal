const base = "BASE_URL", pair = "PAIR_KEY"
const slot = base + "/jornal/" + pair.slice(0,16)
async function load(path, token, method) {
  const req = new Request(base + path)
  req.method = method
  req.headers = {Authorization: "Bearer " + token}
  req.timeoutInterval = 20
  const body = await req.loadString()
  if (req.response.statusCode === 401) throw Error("Получите новую ссылку через /widget")
  if (req.response.statusCode !== 200) throw Error("Дневник временно недоступен")
  return JSON.parse(body)
}
const w = new ListWidget()
w.setPadding(11,15,11,15)
const gradient = new LinearGradient()
gradient.colors = [new Color("282731"),new Color("111116")]
gradient.locations = [0,1]
w.backgroundGradient = gradient
const gray="b2b1bd", mint="62e4aa"
function label(stack, value, size, color="ffffff", bold=false) {
  const t=stack.addText(value)
  t.font=bold ? Font.semiboldSystemFont(size) : Font.systemFont(size)
  t.textColor=new Color(color)
  t.lineLimit=1
  t.minimumScaleFactor=0.76
}
const head=w.addStack()
head.centerAlignContent()
label(head,"Расписание",15,"ffffff",true)
head.addSpacer()
w.addSpacer(5)
try {
  if (!Keychain.contains(slot)) {
    const data=await load("/connect",pair,"POST")
    Keychain.set(slot,data.token)
  }
  const d=await load("/schedule",Keychain.get(slot),"GET")
  const rows=d.lessons
  const title=d.day===d.today?"Сегодня":"Завтра"
  label(head,title+" · "+d.day.slice(5).split("-").reverse().join("."),12,gray)
  const body=w.addStack()
  body.topAlignContent()
  const left=body.addStack()
  left.layoutVertically()
  left.size=new Size(158,0)
  body.addSpacer(8)
  const right=body.addStack()
  right.layoutVertically()
  label(right,"ДЗ:",13,mint,true)
  if (!rows.length) label(left,"Уроков нет",13,gray)
  const limit=rows.length>6 ? 5 : 6
  for (const x of rows.slice(0,limit)) {
    const row=left.addStack()
    row.centerAlignContent()
    const time=row.addStack()
    time.size=new Size(43,0)
    label(time,x.start||"—",12,gray)
    label(row,x.name||"Урок",12,"ffffff",true)
    left.addSpacer(1)
  }
  if(rows.length>limit) label(left,"Ещё уроков: "+(rows.length-limit),11,gray)
  const tasks=d.homework
  if(!tasks || !tasks.length) label(right,tasks?"Нет заданий":"Нет данных",12,gray)
  else {
    const count=tasks.length>5 ? 4 : 5
    for(const name of tasks.slice(0,count)) {
      right.addSpacer(1)
      label(right,name,12,"ffffff",true)
    }
    if(tasks.length>count) label(right,"Ещё: "+(tasks.length-count),11,gray)
  }
} catch(e) {
  label(w,e.message.includes("/widget") ? e.message : "Нет связи с дневником",13,gray)
}
w.addSpacer()
w.refreshAfterDate=new Date(Date.now()+30*60000)
Script.setWidget(w)
if(!config.runsInWidget) await w.presentMedium()
Script.complete()
