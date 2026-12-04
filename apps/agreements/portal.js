/* App shell: navigation and routing (#/home, #/agreements, #/clients, …), account menu, help, copyright, users and folder browsing. */
(() => {
 const $=id=>document.getElementById(id);let config,user,usersPage=0,editing=null;
 const elem=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
 const csrf=()=>document.querySelector('meta[name="csrf-token"]').content;
 async function api(path,body,signal){const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json','X-CSRF-Token':csrf()},body:body===undefined?undefined:JSON.stringify(body),signal});const d=await r.json();if(r.status===401){window.tfscSignIn('expired');throw Error('Please sign in again.');}if(!r.ok)throw Error(d.error||'Request failed');return d;}
 function error(e){$('app-error').textContent=e.message;$('app-error').hidden=false;}
 function action(text,fn,cls='button button-quiet'){const b=elem('button',text,cls);b.type='button';b.addEventListener('click',()=>Promise.resolve().then(fn).catch(error));return b;}
 // ------------------------------------------------------------------ views and navigation
 const SECTIONS={inbox:'inbox-view',home:'home-view',builder:'builder-view',history:'history-view',users:'users-view',esign:'esign-view',mailboxes:'mailbox-view',reports:'reports-view',activity:'activity-view',admin:'admin-view'};
 const NAV={inbox:'inbox',home:'home',builder:'create',history:'clients',users:'admin',esign:'agreements',mailboxes:'admin',reports:'reports',activity:'activity',admin:'admin'};
 const TITLES={inbox:'Inbox',home:'Home',builder:'Create agreement',history:'Clients',users:'Users & permissions',esign:'Agreements',mailboxes:'Company mailboxes',reports:'Reports',activity:'Activity log',admin:'Admin'};
 function closeMenus(){document.querySelectorAll('.menu-list').forEach(m=>{m.hidden=true;});document.querySelectorAll('[aria-haspopup]').forEach(b=>b.setAttribute('aria-expanded','false'));$('topnav').classList.remove('open');$('nav-toggle').setAttribute('aria-expanded','false');}
 function view(mode,nav){if(mode!=='esign'&&document.body.dataset.view==='esign'&&window.esignLeave&&!window.esignLeave())return false;
  document.body.dataset.view=mode;document.title=`${TITLES[mode]||'TFSC Agreements'} · TFSC Agreements`;
  for(const [key,id] of Object.entries(SECTIONS))$(id).hidden=key!==mode;
  if(mode==='builder'){$('contract-form').hidden=false;if(window.studioActive)window.studioNavigate(window.studioActive());}
  const current=nav||NAV[mode];document.querySelectorAll('[data-nav]').forEach(a=>{if(a.dataset.nav===current)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
  closeMenus();$('app-error').hidden=true;window.scrollTo({top:0});return true;}
 window.portalView=view;
 // Location hash mirrors the screen, so Back/Forward and bookmarks work. mark() records a screen without re-opening it.
 let quiet=null;
 window.portalMark=hash=>{if(location.hash!==hash){quiet=hash;location.hash=hash;}};
 function route(){const hash=location.hash||'#/home';const [,top='home',a='',b='']=hash.split('/');
  const go=(mode,nav,fn)=>{if(view(mode,nav))Promise.resolve().then(fn).catch(error);};
  if(top==='agreements')return go('esign','agreements',()=>window.esignShowList?.(a||'action'));
  if(top==='inbox')return go('inbox','inbox',()=>window.inboxShow?.(a));
  if(top==='templates')return go('esign','templates',()=>window.esignShowList?.('templates'));
  if(top==='envelope'&&/^[a-f0-9]{32}$/.test(a))return go('esign','agreements',()=>window.esignOpen?.(a));
  if(top==='send')return go('esign','agreements',()=>window.esignStart?.());
  if(top==='clients')return go('history','clients',()=>window.clientsShow?.(/^[a-f0-9]{32}$|^import$|^baa-register$|^trash$/.test(a)?a:undefined));
  if(top==='create'&&window.tfscCatalogChanged){window.tfscCatalogChanged=false;location.reload();return;}   // services, pricing or agreement types changed in Admin
  if(top==='create'){const from=document.body.dataset.view;return go('builder','create',()=>window.createEnter?.(from));}
  if(top==='reminders')return go('admin','agreements',()=>window.remindersShowCentre?.(['sent','held','attention'].includes(a)?a:'upcoming'));
  if(top==='reports')return go('reports','reports',()=>window.reportsShow?.(a||'insights'));
  if(top==='activity'&&user.role!=='user')return go('activity','activity',()=>window.activityShow?.());
  if(top==='admin'&&user.role!=='user'){
   if(a==='users')return go('users','admin',loadUsers);
   if(user.role==='super_admin'){if(a==='mailboxes')return go('mailboxes','admin',()=>window.esignShowMailboxes?.());if(['companies','email-trust','workspace'].includes(a))return go('admin','admin',()=>window.adminShow?.(a));if(['services','agreement-types','system'].includes(a))return go('admin','admin',()=>window.catalogShow?.(a));if(a==='clauses')return go('admin','admin',()=>window.clausesShow?.());if(a==='integrations')return go('admin','admin',()=>window.integrationsShow?.());if(a==='reminders')return go('admin','admin',()=>window.remindersShowAdmin?.(['optouts','guards'].includes(b)?b:'rules'));}
   return go('users','admin',loadUsers);}
  const denied={activity:'the Activity log',admin:'the Admin screens'}[top];
  go('home','home',async()=>{await window.homeShow?.();if(denied){$('app-error').textContent='You do not have access to '+denied+'. Ask an administrator if you need it.';$('app-error').hidden=false;}});void b;}
 window.addEventListener('hashchange',()=>{if(quiet===location.hash){quiet=null;return;}quiet=null;const p=$('company-picker');if(p&&!p.hidden){p.hidden=true;document.body.classList.remove('picking');}if(config)route();});
 window.portalRoute=hash=>{if(location.hash===hash)route();else location.hash=hash;};
 window.showBuilder=()=>window.portalRoute('#/create');
 document.querySelectorAll('[data-step]').forEach(b=>b.addEventListener('click',()=>{if(document.body.dataset.view!=='builder')window.portalRoute('#/create');}));
 // Menus: the admin menu, the account menu and the mobile navigation.
 document.querySelectorAll('[aria-haspopup="true"]').forEach(button=>button.addEventListener('click',event=>{event.stopPropagation();const list=button.nextElementSibling;const open=list.hidden;closeMenus();list.hidden=!open;button.setAttribute('aria-expanded',String(open));if(open)list.querySelector('a,button')?.focus();}));
 document.addEventListener('click',event=>{if(!event.target.closest('.menu-list'))closeMenus();});
 document.addEventListener('keydown',event=>{if(event.key==='Escape')closeMenus();});
 document.querySelectorAll('.menu-list a').forEach(a=>a.addEventListener('click',closeMenus));
 $('nav-toggle').addEventListener('click',event=>{event.stopPropagation();const open=!$('topnav').classList.contains('open');closeMenus();$('topnav').classList.toggle('open',open);$('nav-toggle').setAttribute('aria-expanded',String(open));});
 $('footer-help').onclick=()=>$('help-dialog').showModal();
 const ROLE={user:'User',admin:'Admin',super_admin:'Super Admin'};
 window.portalReady=c=>{config=c;user=c.user;const ws=c.workspace||{};
  $('account-name').textContent=user.name;$('account-role').textContent=ROLE[user.role]||user.role;$('account-email').textContent=user.email;
  $('user-avatar').textContent=user.name.split(/\s+/).filter(Boolean).slice(0,2).map(x=>x[0].toUpperCase()).join('')||'·';
  setTimeout(()=>window.inboxCount?.());$('nav-admin').hidden=user.role==='user';$('team-everyone').hidden=user.role!=='super_admin';$('nav-activity').hidden=user.role==='user';
  document.querySelectorAll('#nav-admin [data-super]').forEach(a=>{a.hidden=user.role!=='super_admin';});
  $('signature-settings-link').hidden=user.role!=='super_admin';
  if(ws.help_email){$('help-email-link').textContent=ws.help_email;$('help-email-link').href='mailto:'+ws.help_email;$('help-email-button').href='mailto:'+ws.help_email+'?subject='+encodeURIComponent((ws.portal_name||'TFSC Agreements')+' support');}
  $('copyright').textContent=`© ${ws.year||new Date().getFullYear()} ${ws.copyright_holder||'TFSC Agreements'}. All rights reserved.`;
  if(c.crm&&!$('nav-review')){const review=elem('a','Agreement review');review.href='/reviews';review.id='nav-review';$('topnav').insertBefore(review,$('nav-admin'));}
  window.clientsReady?.(c);window.esignReady?.(c);window.homeReady?.(c);window.reportsReady?.(c);window.adminReady?.(c);window.catalogReady?.(c);
  if(!c.local){$('folder-explanation').textContent='Choose a folder in managed server storage. Download completed documents to save a copy on your computer.';const note=document.querySelector('.privacy-note p');if(note)note.textContent='Agreements are kept in your secure workspace and its managed storage.';}
  const params=new URLSearchParams(location.search);const envelope=params.get('envelope');
  if(envelope&&/^[a-f0-9]{32}$/.test(envelope))history.replaceState(null,'','/#/envelope/'+envelope);
  else if(params.get('view')==='signatures')history.replaceState(null,'','/#/agreements');
  if(!params.get('client'))setTimeout(route);};
 $('logout').onclick=async()=>{try{await api('/api/auth/logout',{});window.tfscLeaving=true;location.href='/login';}catch(e){error(e);}};
 $('account-password').onclick=()=>{closeMenus();$('password-dialog').showModal();};
 $('password-form').onsubmit=async e=>{e.preventDefault();try{const d=await api('/api/auth/password',{current_password:$('current-password').value,password:$('account-new-password').value});document.querySelector('meta[name="csrf-token"]').content=d.csrf;$('password-form').reset();$('password-dialog').close();}catch(e){$('password-message').textContent=e.message;}};
 window.waitForGeneration=async(id,progress)=>{for(;;){const job=await api('/api/jobs/'+id);if(job.state==='succeeded')return job.result;if(job.state==='failed')throw Error(job.error||'Generation failed. See the client profile.');progress(job.state==='queued'?(job.ahead?`Queued for generation… ${job.ahead} ahead of you`:'Queued for generation…'):'Creating Word & PDF…');await new Promise(r=>setTimeout(r,1500));}};
 // ------------------------------------------------------------------ output folder browser (builder step 5)
 let folderParent='',browseController;
 async function browse(path){if(browseController)browseController.abort();browseController=new AbortController();const controller=browseController,timer=setTimeout(()=>controller.abort(),8000);$('folder-status').textContent='Loading folders…';try{const d=await api('/api/folders',{path},controller.signal);folderParent=d.parent||'';$('folder-up').disabled=!folderParent;if(d.path)$('folder-path').value=d.path;$('folder-list').replaceChildren();for(const f of d.roots||[]){$('folder-list').append(action(f,()=>browse(f),'folder-entry'));}for(const f of d.entries||[]){$('folder-list').append(action('▱ '+f.name,()=>browse(f.path),'folder-entry'));}$('folder-status').textContent=d.truncated?'Showing the first 300 folders. Enter a more specific path.':d.path?'Select this folder, open a subfolder, or enter a new path.':'Choose a location.';}catch(e){if(controller===browseController)$('folder-status').textContent=e.name==='AbortError'?'This folder took too long to respond. Enter a path directly or choose another location.':e.message;}finally{clearTimeout(timer);}}
 window.chooseOutputFolder=()=>{$('folder-path').value=$('output_root').value;$('folder-dialog').showModal();browse($('output_root').value);};$('folder-go').onclick=()=>browse($('folder-path').value);$('folder-up').onclick=()=>browse(folderParent);$('folder-roots').onclick=()=>browse('');$('folder-path').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();browse($('folder-path').value);}};$('folder-select').onclick=()=>{const value=$('folder-path').value.trim();if(!value){$('folder-status').textContent='Enter a folder path first.';return;}$('output_root').value=value;$('output_root').dispatchEvent(new Event('input',{bubbles:true}));$('folder-dialog').close();};$('folder-dialog').addEventListener('close',()=>browseController?.abort());
 // ------------------------------------------------------------------ users and permissions
 const chip=(text,tone)=>elem('span',text,'chip chip-'+tone);
 async function loadUsers(){const d=await api('/api/users?q='+encodeURIComponent($('users-search').value)+'&page='+usersPage);$('users-table').replaceChildren();for(const u of d.users){const row=elem('tr');const name=elem('td');const who=elem('div','','person');who.append(elem('span',u.name.split(/\s+/).slice(0,2).map(x=>x[0]||'').join('').toUpperCase(),'avatar avatar-sm'));const text=elem('div');const mail=elem('small',u.email);mail.title=u.email;text.append(elem('strong',u.name),mail);who.append(text);name.append(who);const role=elem('td');role.append(chip(ROLE[u.role]||u.role,u.role==='user'?'neutral':'info'));const status=elem('td');status.append(chip(u.active?'Active':'Disabled',u.active?'success':'muted'));const access=elem('td');access.append(teamSummary(u));row.append(name,role,elem('td',u.role==='super_admin'?'All companies':u.companies.join(', ')),access,status);const actions=elem('td','','row-actions');if(u.id!==user.id&&(user.role==='super_admin'||u.admin_id===user.id)){actions.append(action('Permissions',()=>editUser(u)),action(u.active?'Disable':'Enable',()=>setActive(u),u.active?'button button-quiet button-danger-quiet':'button button-quiet'),action('Reset password',async()=>{if(!confirm('Reset this user’s password and sign them out?'))return;const d=await api('/api/users/'+u.id,{reset_password:true});showSecret(u.email,d.temporary_password);}));}row.append(actions);$('users-table').append(row);}$('users-prev').disabled=usersPage===0;$('users-next').disabled=!d.has_more;$('users-page').textContent='Page '+(usersPage+1);}
 // Disable / enable. Disabling an Admin who manages people first asks who takes those people over.
 async function setActive(u,reassign){const body={active:!u.active};if(reassign!==undefined)body.reassign_to=reassign;
  const r=await fetch('/api/users/'+u.id,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf()},body:JSON.stringify(body)});const d=await r.json();
  if(r.status===409&&d.needs==='reassign_to')return askSuccessor(u,d);
  if(!r.ok)throw Error(d.error||'Request failed');await loadUsers();}
 async function askSuccessor(u,d){const dlg=elem('dialog','','portal-dialog');const body=elem('div','','dialog-body');const title=elem('h2','Who takes over '+u.name+'’s team?');title.id='successor-title';dlg.setAttribute('aria-labelledby','successor-title');
  const list=elem('ul','','successor-team');d.team.slice(0,30).forEach(n=>list.append(elem('li',n)));
  const pick=elem('select');pick.id='successor-pick';pick.append(new Option('No assigned Admin (they answer to the Super Admin)',''));
  let page=0;for(;;){const a=await api('/api/admins?page='+page);for(const x of a.users)if(x.id!==u.id)pick.append(new Option(x.name+' · '+x.email,x.id));if(!a.has_more)break;page++;}
  const label=elem('label','Move them to');label.htmlFor='successor-pick';const fieldBox=elem('div','','field');fieldBox.append(label,pick);
  const msg=elem('p','','field-warning');msg.hidden=true;const buttons=elem('div','','dialog-actions-row');
  const cancel=action('Cancel',()=>dlg.close());const go=action('Disable '+u.name,async()=>{try{await setActive(u,pick.value);dlg.close();}catch(e){msg.textContent=e.message;msg.hidden=false;}},'button button-danger');
  buttons.append(cancel,go);body.append(title,elem('p',d.team.length===1?'This person reports to '+u.name+' and keeps working without interruption:':'These '+d.team.length+' people report to '+u.name+' and keep working without interruption:','portal-note'),list,fieldBox,msg,buttons);
  dlg.append(body);dlg.addEventListener('close',()=>dlg.remove());document.body.append(dlg);dlg.showModal();pick.focus();}
 function permissions(selected=[]){$('company-permissions').replaceChildren();for(const company of config.entities){const label=elem('label'),input=elem('input');input.type='checkbox';input.value=company.name;input.checked=selected.includes(company.name);label.append(input,document.createTextNode(company.name));$('company-permissions').append(label);}}
 function svcGroups(){const groups=[];const seen=new Set();const std=(config.catalog||[]).filter(s=>!seen.has(s.id)&&seen.add(s.id));if(std.length)groups.push(['Standard services',std]);for(const e of (config.entities||[]))if(Array.isArray(e.services)&&e.services.length){const list=e.services.filter(s=>!seen.has(s.id)&&seen.add(s.id));if(list.length)groups.push([e.short||e.name,list]);}return groups;}
 function servicePermissions(selected){const box=$('service-permissions');box.replaceChildren();const all=selected==null;for(const [label,list] of svcGroups()){box.append(elem('p',label,'perm-group'));const grid=elem('div','','perm-grid');for(const s of list){const lab=elem('label'),i=elem('input');i.type='checkbox';i.value=s.id;i.checked=all||selected.includes(s.id);lab.append(i,document.createTextNode(s.name));grid.append(lab);}box.append(grid);}}
 function customToggle(checked){let l=$('custom-services-label');if(!l){l=elem('label','','check-inline');l.id='custom-services-label';const i=elem('input');i.type='checkbox';i.id='custom-services';l.append(i,document.createTextNode(' May add custom services (only matters when some services above are unticked)'));$('service-permissions-wrap').append(l);}$('custom-services').checked=!!checked;}
 function collectServices(){const boxes=[...$('service-permissions').querySelectorAll('input[type=checkbox]')];const checked=boxes.filter(i=>i.checked).map(i=>i.value);return (boxes.length&&checked.length===boxes.length)?null:checked;}
 // Team access to agreements (release 5.6): one switch, then what the person may do with everyone's work.
 const TEAM=[['view','See every client, agreement and envelope','Read-only: client records, agreements, envelopes, their status and history'],
  ['create','Create agreements for any client','Generate agreements and update client details for clients other people added'],
  ['send','Send and follow up on any envelope','Send, resend, remind, add follow-up notes and mark tests on anyone’s envelopes'],
  ['replies','Read and answer client replies','The Inbox: every client email reply, answered from the company mailbox, marked handled'],
  ['correct','Correct, resend or void anyone’s envelope','Change wording, documents and recipients of envelopes other people sent']];
 const TEAM_DEFAULT={view:true,create:true,send:true,replies:true,correct:false};
 function teamSection(current,role){const wrap=$('team-access-wrap');wrap.hidden=role==='super_admin';const box=$('team-rights');box.replaceChildren();
  const mine=user.role==='super_admin'?null:(user.team_access||{});const on=!!(current&&current.view);$('team-on').checked=on;
  for(const [key,label,hint] of TEAM.slice(1)){const l=elem('label','','team-right');const i=elem('input');i.type='checkbox';i.value=key;i.checked=on?!!current[key]:!!TEAM_DEFAULT[key];
   const allowed=!mine||!!mine[key];if(!allowed){i.disabled=true;if(!on)i.checked=false;}
   const text=elem('span');text.append(elem('strong',label),elem('small',allowed?hint:hint+'. Only a Super Admin can give this right.'));l.append(i,text);box.append(l);}
  const note=$('team-note');note.textContent=mine&&!mine.view?'You can give team access only if you have it yourself. Ask a Super Admin.':'Every change to team access is recorded in the Activity log.';
  $('team-on').disabled=!!(mine&&!mine.view);syncTeam();}
 function syncTeam(){const on=$('team-on').checked;$('team-rights').classList.toggle('is-off',!on);$('team-rights').querySelectorAll('input').forEach(i=>{if(!i.dataset.locked)i.dataset.locked=i.disabled?'1':'0';i.disabled=!on||i.dataset.locked==='1';});}
 $('team-on').addEventListener('change',syncTeam);
 $('user-role').addEventListener('change',()=>{if(!editing)$('team-access-wrap').hidden=$('user-role').value==='super_admin';});
 function collectTeam(){if($('team-on').disabled)return undefined;if($('team-access-wrap').hidden||!$('team-on').checked)return null;const t={view:true};$('team-rights').querySelectorAll('input').forEach(i=>{t[i.value]=i.checked;});return t;}
 function teamSummary(u){if(u.role==='super_admin')return chip('Everything','info');const t=u.team_access||{};if(!t.view)return chip('Own work','neutral');
  const extra=TEAM.slice(1).filter(([k])=>t[k]).map(([k])=>({create:'create',send:'send',replies:'replies',correct:'correct'}[k]));const c=chip('Team','success');c.title='Sees everyone’s work'+(extra.length?'; may '+extra.join(', '):'; view only');const wrap=elem('span','','team-cell');wrap.append(c,elem('small',extra.length?extra.join(' · '):'view only'));return wrap;}
 $('team-everyone').onclick=()=>{const dlg=elem('dialog','','portal-dialog');const head=elem('div','','dialog-heading');head.append(elem('h2','Team access for everyone'));const body=elem('div','','dialog-body');
  body.append(elem('p','Give every active Admin and User the same team access. You can still change one person afterwards under Permissions.','portal-note'));
  const sw=elem('label','','team-switch');const on=elem('input');on.type='checkbox';on.checked=true;const swText=elem('span');swText.append(elem('strong','Team access to agreements'),elem('small','Off: everyone goes back to seeing only their own work.'));sw.append(on,swText);body.append(sw);
  const rights=elem('div','','team-rights');for(const [key,label,hint] of TEAM.slice(1)){const l=elem('label','','team-right');const i=elem('input');i.type='checkbox';i.value=key;i.checked=!!TEAM_DEFAULT[key];const t=elem('span');t.append(elem('strong',label),elem('small',hint));l.append(i,t);rights.append(l);}body.append(rights);
  on.onchange=()=>{rights.classList.toggle('is-off',!on.checked);rights.querySelectorAll('input').forEach(i=>{i.disabled=!on.checked;});};
  const msg=elem('p','','field-warning');msg.hidden=true;const row=elem('div','','dialog-actions-row');
  row.append(action('Cancel',()=>dlg.close()),action('Apply to everyone',async()=>{const team=on.checked?Object.fromEntries([['view',true],...[...rights.querySelectorAll('input')].map(i=>[i.value,i.checked])]):null;
   try{const d=await api('/api/users/team-access',{team_access:team});dlg.close();await loadUsers();const s=$('status-message');s.textContent=d.changed?`Team access updated for ${d.changed} ${d.changed===1?'person':'people'}.`:'Everyone already had this access.';s.hidden=false;}catch(e){msg.textContent=e.message;msg.hidden=false;}},'button button-primary'));
  body.append(msg,row);dlg.append(head,body);dlg.addEventListener('close',()=>dlg.remove());document.body.append(dlg);dlg.showModal();};
 async function editUser(u){editing=u||null;$('user-form').reset();$('user-message').replaceChildren();$('user-save').hidden=false;$('user-cancel').textContent='Cancel';$('user-foot').textContent=u?'':'A temporary password is shown once, after saving.';$('user-dialog-title').textContent=u?'Edit user':'Create user';$('new-user-fields').hidden=!!u;$('service-permissions-wrap').hidden=false;teamSection(u?u.team_access:TEAM_DEFAULT,u?u.role:'user');permissions(u?.companies||[]);servicePermissions(u?u.services:null);customToggle(u?u.custom_services:false);$('user-name').required=!u;$('user-email').required=!u;$('user-role').replaceChildren();for(const role of user.role==='super_admin'?['user','admin','super_admin']:['user']){const option=elem('option',ROLE[role]);option.value=role;$('user-role').append(option);}$('manager-field').hidden=user.role!=='super_admin';$('user-manager').replaceChildren(new Option('No assigned Admin',''));if(user.role==='super_admin'&&!u){let page=0;for(;;){const d=await api('/api/admins?page='+page);for(const a of d.users)$('user-manager').append(new Option(a.name+' · '+a.email,a.id));if(!d.has_more)break;page++;}}$('user-dialog').showModal();}
 function showSecret(email,password){$('user-dialog-title').textContent='Temporary sign-in details';$('new-user-fields').hidden=true;$('company-permissions').replaceChildren();$('service-permissions').replaceChildren();$('service-permissions-wrap').hidden=true;$('team-access-wrap').hidden=true;$('user-save').hidden=true;$('user-cancel').textContent='Close';$('user-foot').textContent='';$('user-message').replaceChildren(elem('p',`Email: ${email}\nTemporary password: ${password}\n\nShare privately. The user must change this password at first sign-in.`, 'secret-result'));if(!$('user-dialog').open)$('user-dialog').showModal();}
 $('add-user').onclick=()=>editUser(null).catch(error);
 $('services-all').onclick=()=>$('service-permissions').querySelectorAll('input').forEach(i=>i.checked=true);
 $('services-none').onclick=()=>$('service-permissions').querySelectorAll('input').forEach(i=>i.checked=false);
 $('user-form').onsubmit=async e=>{e.preventDefault();$('user-save').disabled=true;try{const companies=[...$('company-permissions').querySelectorAll('input:checked')].map(i=>i.value);const services=collectServices();const team_access=collectTeam();const d=await api(editing?'/api/users/'+editing.id:'/api/users',editing?{companies,services,custom_services:$('custom-services').checked,...(editing.role!=='super_admin'&&team_access!==undefined?{team_access}:{})}:{custom_services:$('custom-services').checked,name:$('user-name').value,email:$('user-email').value,role:$('user-role').value,admin_id:$('user-manager').value,companies,services,...(team_access!==undefined?{team_access}:{})});if(d.temporary_password){showSecret(d.user.email,d.temporary_password);window.tfscDialogs?.remember($('user-dialog'));}else $('user-dialog').close();await loadUsers();}catch(e){$('user-message').textContent=e.message;}finally{$('user-save').disabled=false;}};
 $('users-refresh').onclick=()=>{usersPage=0;loadUsers().catch(error);};$('users-search').onkeydown=e=>{if(e.key==='Enter')$('users-refresh').click();};$('users-prev').onclick=()=>{usersPage--;loadUsers().catch(error);};$('users-next').onclick=()=>{usersPage++;loadUsers().catch(error);};
})();
