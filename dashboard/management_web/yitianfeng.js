'use strict';
// Yitianfeng: plan coordinates follow the supplied aerial image (north at top).
// Heights, floor modules and landscape detailing are visual estimates, not survey data.
window.Yitianfeng = (() => {
  const plan=[
    [5,178,185,166,76,16],[6,409,299,196,74,23],
    [7,341,472,198,74,24],[8,241,646,198,74,24],
    [9,714,286,116,141,20],[10,724,531,126,150,31],[11,999,299,120,182,34]
  ].map(([id,x,y,w,d,f])=>({id,x,y,w,d,f,h:f*15,lot:id<=8?3:2}));
  const cache=new Map();
  function texture(key,w,h,paint){
    if(!cache.has(key)){
      const c=document.createElement('canvas');c.width=w;c.height=h;
      paint(c.getContext('2d'),w,h);
      cache.set(key,c);
    }
    return cache.get(key);
  }
  function random(seed){return ()=>{seed=(Math.imul(1664525,seed)+1013904223)>>>0;return seed/4294967296}}
  function glaze(id,side,w,h,f){
    const office=id===11, rand=random(id*14+side);
    return texture('glass'+id+'-'+side+'-'+w+'-'+h,Math.round(w*3),h*3,(c,W,H)=>{
      const g=c.createLinearGradient(0,0,W*.35,H);
      ['#c2d4de','#8da7b9','#526c80','#2d4353','#213443'].forEach((k,i)=>g.addColorStop(i/4,k));
      c.fillStyle=g;c.fillRect(0,0,W,H);
      if([11,111,112].includes(id)){
        const vertical=side%2||id===111;
        const cols=Math.round(w/(vertical?12:7));
        const reflection=c.createLinearGradient(0,0,W,H*.55);
        ['#344354','#7793aa','#253443','#495969','#192638'].forEach((color,i)=>reflection.addColorStop(i/4,color));
        c.fillStyle=reflection;c.fillRect(0,0,W,H);
        for(let i=0;i<cols;i++){
          const x=i*W/cols;
          for(let j=0;j<f;j++){
            const y=j*H/f;
            c.fillStyle=rand()<.5?'#e5f3ff1f':'#0e182738';
            c.fillRect(x,y,W/cols,H/f);
            c.fillStyle='#162030';c.fillRect(x,y+H/f*.68,W/cols,H/f*.32);
          }
          c.fillStyle='#d7ddda';c.fillRect(x,0,vertical?4:1.4,H);
          c.fillStyle='#101d27';c.fillRect(x+(vertical?4:1.4),0,2,H);
        }
        c.fillStyle='#f0f0e9';
        for(let j=0;j<f;j++)c.fillRect(0,j*H/f,W,vertical?(j%3?1:4):6);
        for(const x of [0,W-10])c.fillRect(x,0,10,H);
        c.fillRect(0,0,W,9);c.fillRect(0,H-7,W,7);
        return;
      }
      const unit=H/f, bays=Math.max(5,Math.round(w/(office?8:10))), b=W/bays;
      for(let i=0;i<bays;i++){
        const x=b*i;
        c.fillStyle='rgba(16,36,50,'+rand()*.3+')';c.fillRect(x,0,b,H);
        const spine=!office && (i===1 || i===bays-2 || (bays>14 && i===Math.floor(bays/2)));
        for(let j=0;j<f;j++){
          const y=j*unit;
          if(rand()<.6){
            c.fillStyle=rand()<.036?'#f5d7a399':rand()<.5?'#12223155':'#f3eee944';
            c.fillRect(x+2,y+2,b-4,unit*(.2+rand()*.7));
          }
          c.fillStyle='#152530';c.fillRect(x,y+unit-8,b,8);
          c.fillStyle='#97a6af';c.fillRect(x,y+unit-6,b,office?2:5);
          c.fillStyle='#f3f5ee';c.fillRect(x,y+unit-2,b,1.8);
          c.fillStyle='#182733';c.fillRect(x+b*.5,y,1.8,unit-8);
          if(!office && i%5<2){
            c.fillStyle='#33455488';c.fillRect(x,y+unit*.53,b,unit*.35);
            c.fillStyle='#d7dee4';c.fillRect(x,y+unit*.52,b,1.6);
          }
        }
        c.fillStyle='#253340';c.fillRect(x,0,3,H);
        c.fillStyle='#d0dbe1';c.fillRect(x+2,0,2,H);
        if(!office&&bays>12&&i%6===3){
          for(let j=1;j<f;j++){
            const y=j*unit;
            c.fillStyle='#122433a1';c.fillRect(x,y,b*2,unit*.42);
            c.fillStyle='#e8e5da';c.fillRect(x,y-5,b*2,6);
            c.fillStyle='#67818a';c.fillRect(x,y-18,b*2,13);
            c.fillStyle='#dae5e7';c.fillRect(x,y-19,b*2,2);
          }
        }
        if(spine){
          c.fillStyle='#15202abb';c.fillRect(x,0,b,H);
          c.fillStyle='#d9d3c8';c.fillRect(x+2,0,b*.48,H);
          c.fillStyle='#8c837a';c.fillRect(x+b*.48,0,b*.14,H);
        }
      }
      for(const x of [0,W-9]){
        c.fillStyle='#e3ded6';c.fillRect(x,0,9,H);
      }
      c.fillStyle='#111f2b';c.fillRect(0,0,W,9);
      c.fillStyle='#ede6db';c.fillRect(0,0,W,5);
      c.fillStyle='#1c2935';c.fillRect(0,H-54,W,54);
      for(let x=0;x<W;x+=32){
        c.fillStyle='#bdafa0';c.fillRect(x,H-54,7,54);
        c.fillStyle='#ffe8be';c.fillRect(x+8,H-47,20,3);
      }
    });
  }
  function canopy(i){
    return texture('tree'+i,110,120,c=>{
      const r=random(i+39), tone=[89,106,76,134,97,42][i];
      for(let k=0;k<460;k++){
        const a=r()*Math.PI*2, rad=Math.sqrt(r())*42;
        const x=Math.cos(a)*rad,y=Math.sin(a)*rad;
        const l=20+(42-rad)*.31-x*.18-y*.27+r()*13;
        c.fillStyle='hsl('+tone+' 33% '+l+'%)';
        c.beginPath();c.arc(55+x,56+y,2+r()*9,0,7);c.fill();
      }
    });
  }
  const trees=[];
  function ground(){
    return texture('plan',2680,1660,(c,W,H)=>{
      const r=random(3203);
      c.scale(2,2);c.translate(45,45);
      function rect(x,y,w,h,color,radius=0){
        c.fillStyle=color;c.beginPath();c.roundRect(x,y,w,h,radius);c.fill();
      }
      function line(points,color,width,dash=[]){
        c.beginPath();for(const p of points)c.lineTo(...p);
        c.setLineDash(dash);c.strokeStyle=color;c.lineWidth=width;c.stroke();c.setLineDash([]);
      }
      function avenue(x,y,ex,ey,n,size=15){
        for(let i=0;i<n;i++){
          const t=i/(n-1);
          trees.push([x+(ex-x)*t+r()*5,y+(ey-y)*t+r()*5,size*(.7+.5*r()),Math.floor(r()*5)]);
        }
      }
      rect(-45,-45,1340,830,'#545d62');
      line([[-45,0],[1295,0]],'#f6d79a',2);
      for(const y of [-27,-13,14,28,730,759])line([[-45,y],[1295,y]],'#e0e3d9',1.4,[17,14]);
      for(const x of [15,592,1205])line([[x,20],[x,784]],'#efeddf',1.4,[15,11]);
      for(const x of [42,509,629,1119])for(let i=0;i<14;i++)rect(x,-40+6*i,20,3,'#e5e6dc');
      for(const x of [572,1180])for(let i=0;i<9;i++){rect(x+i*5,55,2.6,22,'#fff');rect(x+i*5,690,2.6,22,'#fff')}
      for(const x of [40,624]){
        const width=x===40?523:552;
        rect(x,43,width,669,'#e3dccb',27);
        rect(x+9,53,width-18,648,'#79935e',21);
        rect(x+30,76,width-60,600,'#b9b8aa',14);
        rect(x+43,88,width-86,574,'#718e5b',12);
        avenue(x+23,63,x+width-30,63,19,19);
        avenue(x+16,98,x+16,665,22,18);
        avenue(x+width-20,99,x+width-20,656,23,16);
        avenue(x+30,690,x+width-28,690,21,14);
      }
      for(let i=0;i<70000;i++){
        const x=r()*1290,y=r()*754;
        rect(x,y,1+r()*2,1,r()>.5?'#ffffff12':'#00000012');
      }
      // West garden: central lawn, stepped water edge, shaded pavilion and exercise court.
      rect(79,263,192,166,'#d7cbb2',5);
      rect(94,275,151,144,'#30656a',5);
      rect(102,282,136,130,'#4b9495',5);
      rect(94,293,128,107,'#82a05e',6);
      rect(80,316,37,77,'#454f46',2);
      for(let k=0;k<12;k++)rect(80,316+k*6,37,3,'#bd976e');
      rect(84,454,117,84,'#dbc6a3',24);
      rect(94,462,95,66,'#769e9c',20);
      for(const x of [121,161]){
        c.beginPath();c.arc(x,494,17,0,7);c.fillStyle='#cfa072';c.fill();c.strokeStyle='#fef2cc';c.lineWidth=2;c.stroke();
      }
      avenue(92,280,216,280,7);avenue(231,300,231,398,6);
      avenue(89,433,201,433,7);avenue(85,546,181,546,6);
      for(const pts of [[[110,579],[206,579],[239,536],[459,536],[459,685]],[[262,231],[262,403],[503,403]],[[343,58],[343,186],[535,186]],[[101,250],[279,250],[308,216],[513,216]]]){
        line(pts,'#bcae95',20);line(pts,'#e4dfcc',15);
      }
      rect(373,583,63,62,'#b98262',8);rect(378,588,53,52,'#72938b',5);
      for(let y=0;y<4;y++)rect(382,593+y*12,44,1,'#fbf7dd');
      rect(810,100,68,541,'#d7d3c5',10);
      rect(814,104,18,533,'#98ab71',4);avenue(821,120,821,621,19);
      rect(904,439,203,165,'#cecbbf',4);
      for(let j=0;j<5;j++)for(let i=0;i<6;i++)rect(910+i*32,445+j*31,29,28,'#dad7c9');
      rect(933,490,139,40,'#599293',17);rect(946,497,112,26,'#8eb7b0',12);
      avenue(908,462,1103,462,9);avenue(1105,188,1105,430,13);avenue(914,615,1097,615,9);
      for(const b of plan){
        const x=b.x-b.w/2,y=b.y-b.d/2;
        rect(x-13,y-11,b.w+26,b.d+24,'#b0a897',4);
        rect(x-8,y-7,b.w+16,b.d+15,'#ddd8ca',3);
        avenue(x,y-(b.id===11?44:21),x+b.w,y-(b.id===11?44:21),Math.ceil(b.w/24),12);
        if(b.id!==11)avenue(x,y+b.d+19,x+b.w,y+b.d+19,Math.ceil(b.w/23),10);
        const shadow=b.h*.38;
        c.fillStyle='#11233055';c.beginPath();
        for(const [a,d] of [[x,y],[x+b.w,y],[x+b.w+shadow,y-shadow*.55],[x+b.w+shadow,y+b.d-shadow*.55],[x+b.w,y+b.d],[x,y+b.d]])c.lineTo(a,d);
        c.closePath();c.fill();
      }
      for(const [x,y,size] of trees){
        c.beginPath();c.ellipse(x+size*.44,y-size*.25,size,size*.72,0,0,7);
        c.fillStyle='#172d2480';c.fill();
      }
      for(let i=0;i<37;i++){
        const x=r()*1200,y=[-20,20,727,765][i%4];
        rect(x+2,y+2,20,9,'#21263277',2);
        rect(x,y,19,8,['#f1efe7','#acb1b5','#27343e','#8e4941'][Math.floor(r()*4)],2);
        rect(x+4,y+.6,11,7,'#304354',2);rect(x+6,y+.6,6,7,'#c0c4c3');
      }
    });
  }

  function parcel(name){
    const s=String(name||'').normalize('NFKC');
    if(/[23]\s*[、,和及/]+\s*[23]/.test(s))return 0;
    return Number(s.match(/([23])\s*(?:号)?地块/)?.[1]||0);
  }
  function draw(c,{W,H,yaw,tilt,zoom,dx,dy,lot,groups=[],active='',light=false}) {
    const C=Math.cos(yaw),S=Math.sin(yaw),T=Math.sin(tilt),U=Math.cos(tilt);
    const left=lot===2?603:-45,right=lot===3?603:1295;
    const groupFor=b=>groups.find(g=>g.area===b.id+'栋'&&g.visible.length&&(!parcel(g.rows[0].sub_plot)||parcel(g.rows[0].sub_plot)===b.lot));
    const all=plan.filter(b=>!lot||lot===b.lot);
    const selected=active&&all.find(b=>groupFor(b)?.key===active);
    const buildings=selected?[selected]:all;
    const viewWidth=selected?W-Math.min(225,W*.45)-28:W;
    const bodies=[];
    let body;
    function addFace(points){
      if(!body)return;
      body.moveTo(...points[0]);
      for(const pt of points.slice(1))body.lineTo(...pt);
      body.closePath();
    }
    const corners=(x,y,w,d)=>[[-1,-1],[1,-1],[1,1],[-1,1]].map(([a,b])=>[x+a*w/2,y+b*d/2]);
    const base=corners((left+right)/2,370,right-left,830);
    const depth=(x,y)=>x*S+y*C;
    const project=(x,y,z=0)=>[x*C-y*S,depth(x,y)*T-z*U];
    const footprint=selected?corners(selected.x,selected.y,selected.w+24,selected.d+110):base;
    const bounds=footprint.map(a=>project(...a)).concat(buildings.flatMap(b=>corners(b.x,b.y,b.w,b.d).map(a=>project(...a,b.h+24))));
    const span=i=>[Math.min(...bounds.map(a=>a[i])),Math.max(...bounds.map(a=>a[i]))];
    const [l,r]=span(0),[t,bottom]=span(1);
    const k=Math.max(.05,Math.min((viewWidth-36)/(r-l),(H-124)/(bottom-t)))*zoom;
    function p(x,y,z=0){
      const [a,b]=project(x,y,z);
      return [viewWidth/2+dx+k*(a-(l+r)/2),H/2+dy+14+k*(b-(t+bottom)/2)];
    }
    function face(points,color){
      c.beginPath();for(const pt of points)c.lineTo(...pt);c.closePath();c.fillStyle=color;c.fill();
    }
    function box(x,y,w,d,z,h,color,tower){
      const pts=corners(x,y,w,d);
      for(let i=0;i<4;i++){
        const a=pts[i],b=pts[(i+1)%4];
        const A=p(...a,z+h),B=p(...b,z+h);
        if(A[0]-B[0]<.001)continue;
        addFace([A,B,p(...b,z),p(...a,z)]);
        if(tower){
          c.save();
          c.transform(A[0]-B[0],A[1]-B[1],0,h*k*U,...B);
          c.drawImage(glaze(tower.id,i,i%2?d:w,h,tower.f),0,0,1,1);
          c.fillStyle=i%2?'#0a1b3452':'#fff8d709';c.fillRect(0,0,1,1);c.restore();
        }else face([A,B,p(...b,z),p(...a,z)],i%2?'#53616a':'#9ca6a9');
      }
      const roof=pts.map(a=>p(...a,z+h));
      addFace(roof);
      face(roof,color);
    }
    c.save();
    const groundImage=ground();
    c.shadowColor='#07121b88';c.shadowBlur=26;c.shadowOffsetY=17;
    face(base.map(a=>p(...a,-12)),'#203441');c.restore();
    box((left+right)/2,370,right-left,830,-12,12,'#61726b');
    c.save();c.transform(C*k,S*T*k,-S*k,C*T*k,...p(left,-45));
    c.drawImage(groundImage,(left+45)*2,0,(right-left)*2,1660,0,0,right-left,830);c.restore();
    const objects=trees.filter(([x])=>x>=left&&x<=right).map(([x,y,s,i])=>({x,y,s,i}));
    objects.push(...buildings);
    objects.sort((a,b)=>depth(a.x,a.y)-depth(b.x,b.y));
    for(const obj of objects){
      const {x,y,s,i,w,d,h,id}=obj;
      if(!id){
        const [a,b]=p(x,y),size=s*k;
        c.fillStyle='#70533e';c.fillRect(a-size*.08,b-size*U*1.5,size*.16,size*U*1.5);
        c.drawImage(canopy(i),a-size,b-size*(1+1.32*U),size*2,size*2);
        continue;
      }
      const group=groupFor(obj);
      body=group?new Path2D():null;
      if(group){
        const path=body;
        bodies.unshift({key:group.key,contains:(x,y)=>{
          const scale=c.getTransform().a;
          return c.isPointInPath(path,x*scale,y*scale);
        }});
      }
      box(x,y,w+8,d+8,0,5,'#d7d4c7');
      if(id!==11)box(x,y,w,d,5,h,'#cacaca',obj);
      if(id===11){
        // Recessed transfer level and projecting low-rise lobby below the office tower.
        box(x,y+14,w+22,d+82,4,16,'#949994',{id:112,f:1});
        box(x,y+14,w+22,d+82,20,78,'#dfddd3',{id:111,f:5});
        box(x,y+14,w+10,d+68,98,1,'#818b91');
        box(x,y-8,w-10,d-8,99,28,'#53606a',{id:112,f:2});
        box(x,y,w,d,127,h-122,'#cbd0d1',{id:11,f:28});
        box(x,y,w+2,d+2,h+5,4,'#f2f2ed');
        box(x,y,w-8,d-8,h+9,1,'#65717b');
        for(let n=-2;n<=2;n++)box(x+n*19,y,15,d-25,h+10,2,'#9fa7a7');
        continue;
      }
      if(id!==11){
        for(const sign of [-1,1]){
          const edge=y+sign*(d/2+2);
          if(sign*C<=0)continue;
          box(x,edge,w*.23,9,5,16,'#545c63',{id:105,f:1});
          box(x,edge,w*.29,21,21,2,'#dbd2bf');
        }
      }
      box(x,y,w+5,d+5,h+5,4,'#f4f0e6');
      box(x,y,w-5,d-5,h+9,.5,'#879398');
      for(const sign of id===5?[0]:[-1,1]){
        const a=x+sign*w*.24;
        box(a,y,w*.32,d*.48,h+10,id===5?6:14,'#e8e6df');
        box(a,y,w*.25,d*.38,h+(id===5?16:24),1,'#727f84');
        for(let n=-3;n<=3;n++)face(corners(a+n*w*.033,y,1.3,d*.38).map(q=>p(...q,h+(id===5?17:25))),'#b7bfc1');
      }
    }
    const hits=[];
    const statusColors=light?{healthy:'#087964',offline:'#c23d33',unknown:'#7440be'}:{healthy:'#44e1b5',offline:'#ff8876',unknown:'#c4a5ff'};
    c.save();c.font='600 13px "Microsoft YaHei",sans-serif';c.textAlign='center';c.textBaseline='middle';
    for(const b of buildings){
      const g=groupFor(b);
      const [x,y]=p(b.x,b.y,b.h+26);
      const label=b.id+' 栋'+(g?'  ·  '+g.visible.length:'');
      const w=c.measureText(label).width+(g?32:20);
      if(x<0||x>W||y<-24||y>H)continue;
      const px=Math.max(w/2+4,Math.min(W-w/2-4,x));
      let v;
      for(const d of [-22,-54,14,-86,46]){
        const candidate=Math.max(72,Math.min(H-63,y+d));
        if(!hits.some(h=>Math.abs(h.x-px)<(w+h.w)/2+4&&Math.abs(h.y-candidate)<30)){v=candidate;break}
      }
      if(v===undefined)continue;
      const accent=statusColors[g?.alert]||'#95b8c7';
      c.strokeStyle=light?'#376076':'#a1d6df';c.lineWidth=1;
      c.beginPath();c.moveTo(x,y);c.lineTo(px,v);c.stroke();
      c.beginPath();c.roundRect(px-w/2,v-13,w,26,7);
      c.fillStyle=g&&active===g.key?'#00796a':light?'#fcfffffa':'#071d30f5';
      c.fill();c.stroke();
      if(g){c.beginPath();c.arc(px-w/2+12,v,3.5,0,Math.PI*2);c.fillStyle=accent;c.fill();}
      c.fillStyle=light&&active!==g?.key?'#0e3747':'#fff';c.fillText(label,px+(g?6:0),v);
      hits.push({x:px,y:v,w,key:g?.key});
    }
    c.restore();
    const focus=selected&&groupFor(selected);
    function anchor(i,count,floor,ground){
      const {x,y,w,d,h,f}=selected;
      const z=ground?6:floor?Math.min(h-5,(floor-.5)*h/f):h*.48;
      const offset=((i+.5)/count-.5)*.76;
      const podium=selected.id===11&&z<=99;
      const width=podium?w+22:w, length=podium?d+82:d, cy=podium?y+14:y;
      if(Math.abs(C)>=Math.abs(S))return p(x+width*offset*Math.sign(C),cy+Math.sign(C)*length/2,z);
      return p(x+Math.sign(S)*width/2,cy-length*offset*Math.sign(S),z);
    }
    return {hits:hits.filter(h=>h.key).concat(bodies),focus,anchor};
  }
  return {draw,plan,parcel};
})();
