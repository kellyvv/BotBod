import{H as Q,L as p,s as Z}from"./index-CndQPx3n.js";import"./react-BgWCUZd2.js";const J={light:{surface:"#dedfe2",track:"#c6c5c9",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#f9fafc",frostEdge:"#e2e4e9",text:"#1d1d1f",textMuted:"#6e6e75",well:"rgba(0, 0, 0, 0.055)"},dark:{surface:"#17181c",track:"#34353b",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#2a2c31",frostEdge:"#1c1d21",text:"#f5f5f7",textMuted:"#8d8d95",well:"rgba(255, 255, 255, 0.06)"}};function ee(g){const x=g.replace("#",""),t=parseInt(x.length===3?x.replace(/./g,"$&$&"):x.slice(0,6),16);return[(t>>16&255)/255,(t>>8&255)/255,(t&255)/255]}const te=2.27;function ae(){return{size:[1,1],unit:1,devicePx:1,blurShift:0,center:[0,0],half:[1,1],radius:1,bevel:1,refract:0,mag:0,disp:0,blurC:.35,blurE:2.2,frost:0,rim:.55,caustic:.08,inner:.1,topRefl:.3,shOp:.12,shSoft:34,shOff:22,stretch:[1,1],shift:[0,0],frostCenter:[.98,.98,.99],frostEdge:[.89,.89,.91],surface:[.87,.87,.89],lensOn:1,lightDir:[0,-1],lightMix:0,light:[0,0,1,0],fgHide:0}}const ie=new Float32Array([-1,1,0,1,-1,-1,0,0,1,1,1,1,-1,-1,0,0,1,-1,1,0,1,1,1,1]),se=`#version 300 es
in vec2 aPos;
in vec2 aUv;
out vec2 vUv;
void main() {
  vUv = aUv;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`,re=`#version 300 es
precision highp float;
precision highp int;
precision highp sampler2D;

layout( std140 ) uniform Lens {
  vec2 uSize;
  float uUnit;
  vec2 uCenter;
  vec2 uStretch;
  vec2 uHalf;
  float uRadius;
  float uBevel;
  float uRefract;
  vec2 uShift;
  float uMag;
  float uDisp;
  float uBlurC;
  float uBlurE;
  float uBlurShift;
  vec3 uSurface;
  float uTopRefl;
  vec3 uFrostCenter;
  vec3 uFrostEdge;
  float uFrost;
  float uInner;
  vec2 uLightDir;
  float uLightMix;
  float uDevicePx;
  float uRim;
  float uCaustic;
  vec4 uLight;
  float uLensOn;
  float uFgHide;
  float uShSoft;
  float uShOff;
  float uShOp;
};
uniform sampler2D uBack;
uniform sampler2D uFront;

in vec2 vUv;
out vec4 outColor;

vec2 px;
vec2 p;
vec2 st;
vec2 stBack;
vec4 baseTexel;
vec4 base;
vec2 local;
vec2 q;
float dist;
vec2 qH;
float h;
vec2 qHx;
vec2 qHy;
vec3 normal;
float depth;
float edge;
vec2 qDx;
vec2 qDy;
vec2 sdfDir;
vec2 refr;
vec2 origin;
vec2 magnified;
vec2 atG;
vec2 uvG;
float disp;
vec2 atR;
vec2 uvR;
vec2 stR;
float lod;
vec4 texelR;
vec2 uvGreen;
vec2 stG;
vec4 texelG;
vec2 atB;
vec2 uvB;
vec2 stB;
vec4 texelB;
vec3 glass;
float nx;
float up;
float left;
float right;
float down;
float lightCos;
float facing;
vec3 rimCol;
float away;
float lean;
float rimW;
float aa;
float mask;
vec2 stFg;
vec2 stFront;
vec4 fgTexel;
vec4 fg;
vec2 qNear;
vec2 qFar;
float keep;
vec4 col;

void main() {
  px = ( vec2( vUv.x, ( 1.0 - vUv.y ) ) * uSize );
  p = ( px / vec2( uUnit ) );
  st = vec2( vUv.x, vUv.y );
  stBack = st;
  baseTexel = texture( uBack, stBack );
  base = baseTexel;

  // The lens: this pixel from its centre, and how far outside its edge (negative inside)
  local = ( ( p - uCenter ) / uStretch );
  q = ( ( abs( local ) - uHalf ) + vec2( uRadius ) );
  dist = ( ( length( max( q, 0.0 ) ) + min( max( q.x, q.y ), 0.0 ) ) - uRadius );

  // Surface normal from the bevel height field (0 at the rim, 1 across the flat middle)
  qH = ( ( abs( local ) - uHalf ) + vec2( uRadius ) );
  h = sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qH, 0.0 ) ) + min( max( qH.x, qH.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) );
  qHx = ( ( abs( ( local + vec2( 1.25, 0.0 ) ) ) - uHalf ) + vec2( uRadius ) );
  qHy = ( ( abs( ( local + vec2( 0.0, 1.25 ) ) ) - uHalf ) + vec2( uRadius ) );
  normal = normalize( vec3( ( - ( ( vec2( ( sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qHx, 0.0 ) ) + min( max( qHx.x, qHx.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) ) - h ), ( sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qHy, 0.0 ) ) + min( max( qHy.x, qHy.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) ) - h ) ) / vec2( 1.25 ) ) * vec2( 42.0 ) ) ), 1.0 ) );
  depth = clamp( ( 1.0 - h ), 0.0, 1.0 );
  edge = smoothstep( ( uBevel * 0.35 ), 0.0, ( - dist ) );
  qDx = ( ( abs( ( local + vec2( 1.25, 0.0 ) ) ) - uHalf ) + vec2( uRadius ) );
  qDy = ( ( abs( ( local + vec2( 0.0, 1.25 ) ) ) - uHalf ) + vec2( uRadius ) );
  sdfDir = normalize( vec2( ( ( ( length( max( qDx, 0.0 ) ) + min( max( qDx.x, qDx.y ), 0.0 ) ) - uRadius ) - dist ), ( ( ( length( max( qDy, 0.0 ) ) + min( max( qDy.x, qDy.y ), 0.0 ) ) - uRadius ) - dist ) ) );

  // Refraction with chromatic dispersion; the layers are read where nothing was drawn as the
  // surface the control sits on
  refr = ( - ( ( sdfDir * vec2( uRefract ) ) * vec2( pow( edge, 1.6 ) ) ) );
  origin = ( uCenter + uShift );
  magnified = ( local * vec2( ( 1.0 / ( ( uMag * h ) + 1.0 ) ) ) );
  atG = ( ( ( origin + magnified ) + refr ) * vec2( uUnit ) );
  uvG = clamp( vec2( ( atG.x / uSize.x ), ( 1.0 - ( atG.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  disp = ( uDisp * 0.35 );
  atR = ( ( ( origin + magnified ) + ( refr * vec2( ( disp + 1.0 ) ) ) ) * vec2( uUnit ) );
  uvR = clamp( vec2( ( atR.x / uSize.x ), ( 1.0 - ( atR.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  stR = uvR;
  lod = max( ( mix( uBlurC, uBlurE, pow( edge, 1.3 ) ) + uBlurShift ), 0.0 );
  texelR = textureLod( uBack, stR, lod );
  uvGreen = uvG;
  stG = uvGreen;
  texelG = textureLod( uBack, stG, lod );
  atB = ( ( ( origin + magnified ) + ( refr * vec2( ( 1.0 - disp ) ) ) ) * vec2( uUnit ) );
  uvB = clamp( vec2( ( atB.x / uSize.x ), ( 1.0 - ( atB.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  stB = uvB;
  texelB = textureLod( uBack, stB, lod );
  glass = vec3( ( texelR.xyz + ( vec3( ( 1.0 - texelR.w ) ) * uSurface ) ).x, ( texelG.xyz + ( vec3( ( 1.0 - texelG.w ) ) * uSurface ) ).y, ( texelB.xyz + ( vec3( ( 1.0 - texelB.w ) ) * uSurface ) ).z );

  // Top reflection
  nx = ( local.x / uHalf.x );
  glass = ( glass * pow( clamp( ( vec3( 1.0 ) - ( vec3( 1.0, 1.0, 0.72 ) * vec3( ( ( ( ( smoothstep( 0.75, -0.05, ( local.y / uHalf.y ) ) * ( ( nx * -0.12 ) + 1.0 ) ) * uTopRefl ) * 0.6 ) + 0.02 ) ) ) ), vec3( 0.0 ), vec3( 1.0 ) ), vec3( 0.45454545454545453 ) ) );

  // Frosted resting state
  glass = mix( glass, mix( uFrostCenter, uFrostEdge, pow( depth, 1.6 ) ), uFrost );

  // Inner shading
  up = clamp( ( - sdfDir.y ), 0.0, 1.0 );
  left = clamp( ( - sdfDir.x ), 0.0, 1.0 );
  right = clamp( sdfDir.x, 0.0, 1.0 );
  down = clamp( sdfDir.y, 0.0, 1.0 );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( smoothstep( ( uBevel * -0.19 ), ( uBevel * -0.024 ), dist ) * ( ( ( up + ( left * 0.6 ) ) + ( right * 0.3 ) ) + ( down * 0.15 ) ) ) * uInner ) * 2.2 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( smoothstep( ( uBevel * -0.73 ), ( uBevel * -0.13 ), dist ) * left ) * uInner ) * 2.0 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( exp( ( - pow( ( ( dist + ( uBevel * 0.45 ) ) / ( uBevel * 0.26 ) ), 2.0 ) ) ) * ( ( ( ( right * 0.9 ) + ( up * 0.5 ) ) + ( left * 0.4 ) ) + ( down * 0.3 ) ) ) * uInner ) * 1.5 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );

  // Rim light + fresnel. With a pointer on the page the rim faces the cursor instead: a bright
  // lit side and a faint cool bounce on the far side, so the highlight drifts a little as the
  // cursor moves. Only lean the fixed studio lighting toward the cursor (0.4): a full swing
  // reads as fake.
  lightCos = dot( sdfDir, uLightDir );
  facing = clamp( lightCos, 0.0, 1.0 );
  rimCol = mix( vec3( 1.0, 1.0, 1.0 ), mix( vec3( 0.82, 0.9, 1.08 ), vec3( 1.2, 0.95, 0.78 ), smoothstep( 0.1, -0.5, nx ) ), ( down * 0.6 ) );
  away = clamp( ( - lightCos ), 0.0, 1.0 );
  lean = ( uLightMix * 0.4 );
  rimCol = mix( rimCol, vec3( 0.12, 0.6, 1.2 ), ( mix( left, away, lean ) * 0.85 ) );
  rimW = max( ( uDevicePx * 1.1 ), 1.0 );
  glass = ( glass + ( rimCol * vec3( ( ( ( smoothstep( ( rimW * 1.6 ), 0.0, abs( ( dist + ( rimW * 1.8 ) ) ) ) * mix( ( ( ( ( pow( right, 2.0 ) * exp( ( - pow( ( local.y / 30.0 ), 2.0 ) ) ) ) * 0.9 ) + ( pow( down, 2.0 ) * 0.2 ) ) + ( pow( left, 2.0 ) * 0.55 ) ), ( ( pow( facing, 2.0 ) * 0.9 ) + ( pow( away, 2.0 ) * 0.55 ) ), lean ) ) * uRim ) + ( ( pow( clamp( ( 1.0 - normal.z ), 0.0, 1.0 ), 6.0 ) * mix( right, facing, lean ) ) * 0.02 ) ) ) ) );

  // Caustic
  glass = ( glass + ( vec3( 1.0, 0.92, 0.86 ) * vec3( ( ( smoothstep( 0.72, 0.98, depth ) * down ) * uCaustic ) ) ) );

  // Pointer light (LIGHT in engine.ts): white laid over the glass, strongest under the
  // pointer and falling off evenly to nothing at its radius.
  glass = mix( glass, vec3( 1.0, 1.0, 1.0 ), ( uLight.w * max( ( 1.0 - ( length( ( ( p - uCenter ) - uLight.xy ) ) / max( uLight.z, 0.001 ) ) ), 0.0 ) ) );

  // The edge of the lens, one pixel soft
  aa = max( fwidth( dist ), 0.0001 );
  mask = ( smoothstep( aa, ( - aa ), dist ) * uLensOn );

  // Foreground layer on top (optionally hidden inside the clear lens)
  stFg = vec2( vUv.x, vUv.y );
  stFront = stFg;
  fgTexel = texture( uFront, stFront );
  fg = ( fgTexel * vec4( ( 1.0 - ( ( mask * ( 1.0 - uFrost ) ) * uFgHide ) ) ) );

  // Glass drop shadow (tight + ambient), kept close to the glass and faded at the canvas border
  qNear = ( ( abs( ( local - vec2( 0.0, uShOff ) ) ) - uHalf ) + vec2( uRadius ) );
  qFar = ( ( abs( ( local - vec2( 0.0, ( uShOff * 1.6 ) ) ) ) - uHalf ) + vec2( uRadius ) );
  keep = pow( clamp( ( 1.0 - ( ( clamp( ( ( ( ( ( 1.0 - smoothstep( -6.0, uShSoft, ( ( length( max( qNear, 0.0 ) ) + min( max( qNear.x, qNear.y ), 0.0 ) ) - uRadius ) ) ) * uShOp ) + ( ( 1.0 - smoothstep( -10.0, ( uShSoft * 1.5 ), ( ( length( max( qFar, 0.0 ) ) + min( max( qFar.x, qFar.y ), 0.0 ) ) - uRadius ) ) ) * uShOp ) ) * ( ( smoothstep( -0.1, 0.9, ( local.y / uHalf.y ) ) * 0.92 ) + 0.08 ) ) * smoothstep( -4.0, 14.0, dist ) ), 0.0, 0.85 ) * smoothstep( 0.0, 14.0, min( min( px.x, px.y ), min( ( uSize.x - px.x ), ( uSize.y - px.y ) ) ) ) ) * uLensOn ) ), 0.0, 1.0 ), 0.45454545454545453 );

  // Outside the lens the backdrop under its shadow, inside it the glass, and the foreground over both
  col = ( fg + ( mix( vec4( ( base.xyz * vec3( keep ) ), ( base.w + ( ( 1.0 - base.w ) * ( 1.0 - keep ) ) ) ), vec4( clamp( glass, vec3( 0.0 ), vec3( 1.0 ) ), 1.0 ), mask ) * vec4( ( 1.0 - fg.w ) ) ) );
  outColor = max( vec4( col.xyz, col.w ), 0.0 );
}
`,X=["uSize","uUnit","uCenter","uStretch","uHalf","uRadius","uBevel","uRefract","uShift","uMag","uDisp","uBlurC","uBlurE","uBlurShift","uSurface","uTopRefl","uFrostCenter","uFrostEdge","uFrost","uInner","uLightDir","uLightMix","uDevicePx","uRim","uCaustic","uLight","uLensOn","uFgHide","uShSoft","uShOff","uShOp"];function Y(){const g=document.createElement("canvas");return g.width=2,g.height=2,g}function V(g){var t;const x=(t=g.closest("[data-theme]"))==null?void 0:t.getAttribute("data-theme");return x?x==="dark"?"dark":"light":document.documentElement.classList.contains("dark")?"dark":"light"}function H(g,x){const[t,b,R]=ee(x);g[0]=t,g[1]=b,g[2]=R}async function ne(){const g=document.createElement("canvas"),x=g.getContext("webgl2",{alpha:!0,premultipliedAlpha:!0,antialias:!1,depth:!1,stencil:!1});if(!x)throw new Error("WebGL2 is not available");const t=x;let b=0,R=0,c,o=new Float32Array(0),S=!1;function U(){const e=(h,u)=>{const i=t.createShader(h);return t.shaderSource(i,u),t.compileShader(i),i},a=e(t.VERTEX_SHADER,se),r=e(t.FRAGMENT_SHADER,re),s=t.createProgram();if(t.attachShader(s,a),t.attachShader(s,r),t.bindAttribLocation(s,0,"aPos"),t.bindAttribLocation(s,1,"aUv"),t.linkProgram(s),!t.getProgramParameter(s,t.LINK_STATUS)){if(t.isContextLost())return!1;for(const h of[a,r])t.getShaderParameter(h,t.COMPILE_STATUS)||console.warn("[liquid-glass] control shader failed to compile",t.getShaderInfoLog(h));throw new Error("The glass shader did not link")}t.useProgram(s),t.bindBuffer(t.ARRAY_BUFFER,t.createBuffer()),t.bufferData(t.ARRAY_BUFFER,ie,t.STATIC_DRAW),t.enableVertexAttribArray(0),t.vertexAttribPointer(0,2,t.FLOAT,!1,16,0),t.enableVertexAttribArray(1),t.vertexAttribPointer(1,2,t.FLOAT,!1,16,8);const l=t.getUniformBlockIndex(s,"Lens");t.uniformBlockBinding(s,l,0);const f=t.getActiveUniforms(s,t.getUniformIndices(s,[...X]),t.UNIFORM_OFFSET);return c=Object.fromEntries(X.map((h,u)=>[h,f[u]/4])),o=new Float32Array(t.getActiveUniformBlockParameter(s,l,t.UNIFORM_BLOCK_DATA_SIZE)/4),t.bindBufferBase(t.UNIFORM_BUFFER,0,t.createBuffer()),t.bufferData(t.UNIFORM_BUFFER,o.byteLength,t.DYNAMIC_DRAW),t.uniform1i(t.getUniformLocation(s,"uBack"),0),t.uniform1i(t.getUniformLocation(s,"uFront"),1),t.disable(t.BLEND),t.disable(t.DEPTH_TEST),t.pixelStorei(t.UNPACK_FLIP_Y_WEBGL,!0),t.pixelStorei(t.UNPACK_PREMULTIPLY_ALPHA_WEBGL,!0),t.pixelStorei(t.UNPACK_COLORSPACE_CONVERSION_WEBGL,t.NONE),!0}S=U();function A(e,a,r,s){return t.activeTexture(t.TEXTURE0+a),e?t.bindTexture(t.TEXTURE_2D,e):(e=t.createTexture(),t.bindTexture(t.TEXTURE_2D,e),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_S,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_T,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MAG_FILTER,t.LINEAR),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MIN_FILTER,s?t.LINEAR_MIPMAP_LINEAR:t.LINEAR)),t.texImage2D(t.TEXTURE_2D,0,t.RGBA8,t.RGBA,t.UNSIGNED_BYTE,r),s&&t.generateMipmap(t.TEXTURE_2D),e}const w=new Set,C=window.matchMedia("(prefers-reduced-motion: reduce)");let L=0;const v=()=>{L||(L=requestAnimationFrame(G))};g.addEventListener("webglcontextlost",e=>{e.preventDefault(),S=!1}),g.addEventListener("webglcontextrestored",()=>{for(const e of w)e.bgTex=e.fgTex=null,e.dirty=!0;b=g.width,R=g.height,S=U(),v()});const _=new IntersectionObserver(e=>{for(const a of e)for(const r of w)r.canvas===a.target&&(r.visible=a.isIntersecting,r.visible&&(r.dirty=!0));v()}),O=()=>{w.forEach(e=>e.dirty=!0),v()};new MutationObserver(O).observe(document.documentElement,{attributes:!0,attributeFilter:["data-theme"],subtree:!0}),new MutationObserver(O).observe(document.documentElement,{attributes:!0,attributeFilter:["class"]});function k(e,a){const r=Math.min(window.devicePixelRatio||1,2),s=Math.max(2,Math.round(a.width*r)),l=Math.max(2,Math.round(a.height*r));if(!(s===e.devW&&l===e.devH&&r===e.dpr)){e.devW=s,e.devH=l,e.dpr=r,e.canvas.width=s,e.canvas.height=l;for(const f of[e.bgCanvas,e.fgCanvas])f.width=s,f.height=l}}const d={x:0,y:0,active:!1,moved:!1,mix:0};window.addEventListener("pointermove",e=>{d.x=e.clientX,d.y=e.clientY,d.active=!0,d.moved=!0,v()},{passive:!0}),window.addEventListener("scroll",()=>{d.moved=!0,v()},{passive:!0,capture:!0}),document.documentElement.addEventListener("pointerleave",()=>{d.active=!1,d.moved=!0,v()});for(const e of["pointerdown","pointerup","pointercancel","pointerout"])window.addEventListener(e,v,{passive:!0,capture:!0});const m={x:0,y:0,over:null,id:-1};window.addEventListener("pointermove",e=>{e.pointerId===m.id&&(m.x=e.clientX,m.y=e.clientY,m.over=e.target)},{passive:!0,capture:!0}),window.addEventListener("pointerdown",e=>{e.button!==0||Q.has(e)||(m.x=e.clientX,m.y=e.clientY,m.over=e.target,m.id=e.pointerId)},{passive:!0,capture:!0});const I=e=>{if(e.pointerId===m.id){m.id=-1;for(const a of w)a.light.press=!1}};window.addEventListener("pointerup",I,{passive:!0,capture:!0}),window.addEventListener("pointercancel",I,{passive:!0,capture:!0});const P=e=>{if(e.key!==" "&&e.key!=="Enter")return;const a=e.type==="keydown";if(a&&e.repeat)return;const r=document.activeElement;for(const s of w){const l=s.canvas.parentElement,f=a&&!!r&&!!l&&(l.contains(r)||r.contains(l));f&&!s.light.key&&!s.light.press&&(s.light.x=s.light.y=0),s.light.key=f}v()};window.addEventListener("keydown",P,!0),window.addEventListener("keyup",P,!0),window.addEventListener("focusout",()=>{for(const e of w)e.light.key=!1;v()},!0);function $(e,a,r,s){const l=e.light,f=e.u.light;if(e.lensHx>0&&m.id!==-1&&!l.press){const y=e.canvas.getBoundingClientRect(),z=y.left+e.lensX*a.unit,W=y.top+e.lensY*a.unit,F=e.canvas.parentElement;Math.abs(m.x-z)<=e.lensHx*a.unit&&Math.abs(m.y-W)<=e.lensHy*a.unit&&!!F&&m.over instanceof Node&&F.contains(m.over)&&!F.matches(':disabled, [data-disabled], [aria-disabled="true"]')&&(l.press=!0,l.x=m.x-z,l.y=m.y-W)}const h=l.press||l.key,u=h?p.press:0;let i=!1;s?(l.glow.x=u,l.glow.v=0):i=Z(l.glow,u,h?{omega:2*Math.PI/Math.max(p.rise,.01),zeta:Math.min(1,Math.max(.05,1-p.riseBounce))}:{omega:2*Math.PI/Math.max(p.fade,.01),zeta:1},r);const n=Math.min(1,Math.max(0,l.glow.x)),E=V(e.canvas)==="dark"?p.strengthDark:p.strength,T=Math.min(Math.max(p.sizeMin,p.sizeMax),Math.max(p.sizeMin,p.size*2*Math.max(e.lensHx,e.lensHy)*a.unit)),M=n>0?[l.x/a.unit,l.y/a.unit,T/a.unit,n*Math.min(1,Math.max(0,E))]:[0,0,1,0],N=M[0]!==f[0]||M[1]!==f[1]||M[2]!==f[2]||M[3]!==f[3];if(N)for(let y=0;y<4;y++)f[y]=M[y];return{changed:N,moving:i}}function q(e,a){const r=e.canvas.getBoundingClientRect(),s=d.x-(r.left+e.lensX*a.unit),l=d.y-(r.top+e.lensY*a.unit),h=Math.hypot(s,l)>.5?Math.round(Math.atan2(l,s)*(360/Math.PI)):e.aim,u=a.cursorLight?d.mix:0,i=u===e.u.lightMix&&(u===0||h===e.aim);return h!==e.aim&&(e.aim=h,e.u.lightDir[0]=Math.cos(h*Math.PI/360),e.u.lightDir[1]=Math.sin(h*Math.PI/360)),e.u.lightMix=u,!i}function D(e){if(!S||!e.bgTex||!e.fgTex)return;(b<e.devW||R<e.devH)&&(b=g.width=Math.max(b,e.devW),R=g.height=Math.max(R,e.devH)),t.viewport(0,R-e.devH,e.devW,e.devH),t.activeTexture(t.TEXTURE0),t.bindTexture(t.TEXTURE_2D,e.bgTex),t.activeTexture(t.TEXTURE1),t.bindTexture(t.TEXTURE_2D,e.fgTex);const a=e.u;o.set(a.size,c.uSize),o[c.uUnit]=a.unit,o[c.uDevicePx]=a.devicePx,o[c.uBlurShift]=a.blurShift,o.set(a.center,c.uCenter),o.set(a.half,c.uHalf),o[c.uRadius]=a.radius,o[c.uBevel]=a.bevel,o[c.uRefract]=a.refract,o[c.uMag]=a.mag,o[c.uDisp]=a.disp,o[c.uBlurC]=a.blurC,o[c.uBlurE]=a.blurE,o[c.uFrost]=a.frost,o[c.uRim]=a.rim,o[c.uCaustic]=a.caustic,o[c.uInner]=a.inner,o[c.uTopRefl]=a.topRefl,o[c.uShOp]=a.shOp,o[c.uShSoft]=a.shSoft,o[c.uShOff]=a.shOff,o.set(a.stretch,c.uStretch),o.set(a.shift,c.uShift),o.set(a.frostCenter,c.uFrostCenter),o.set(a.frostEdge,c.uFrostEdge),o.set(a.surface,c.uSurface),o[c.uLensOn]=a.lensOn,o.set(a.lightDir,c.uLightDir),o[c.uLightMix]=a.lightMix,o.set(a.light,c.uLight),o[c.uFgHide]=a.fgHide,t.bufferSubData(t.UNIFORM_BUFFER,0,o),t.drawArrays(t.TRIANGLES,0,6),e.ctx.clearRect(0,0,e.devW,e.devH),e.ctx.drawImage(g,0,0,e.devW,e.devH,0,0,e.devW,e.devH)}function j(e,a){const r=performance.now(),s=e.spec();k(e,s);const l=V(e.canvas),f=J[l],h=e.bgCanvas.getContext("2d"),u=e.fgCanvas.getContext("2d");for(const E of[h,u])E.setTransform(1,0,0,1,0,0),E.clearRect(0,0,e.devW,e.devH),E.setTransform(e.dpr,0,0,e.dpr,0,0);const i=s.draw(h,u,f,l);S&&(e.bgTex=A(e.bgTex,0,e.bgCanvas,!0),e.fgTex=A(e.fgTex,1,e.fgCanvas,!1));const n=e.u;n.size[0]=e.devW,n.size[1]=e.devH,n.unit=s.unit*e.dpr,n.devicePx=1/(s.unit*e.dpr),n.blurShift=Math.log2(Math.max(s.unit*e.dpr/te,.001)),n.center[0]=i.x,n.center[1]=i.y,n.half[0]=Math.max(i.hx,.5),n.half[1]=Math.max(i.hy,.5),n.radius=Math.max(0,Math.min(i.radius,Math.min(i.hx,i.hy)-.5)),n.bevel=Math.max(i.bevel,1),n.refract=i.refract,n.mag=i.mag,n.disp=i.disp,n.blurC=i.blurCenter,n.blurE=i.blurEdge,n.frost=i.frost,n.rim=i.rim,n.caustic=i.caustic,n.inner=i.inner,n.topRefl=i.topRefl,n.shOp=i.shadowOpacity,n.shSoft=i.shadowSoftness,n.shOff=i.shadowOffset,n.stretch[0]=i.stretchX,n.stretch[1]=i.stretchY,n.shift[0]=i.shiftX,n.shift[1]=0,H(n.frostCenter,i.frostCenter??f.frostCenter),H(n.frostEdge,i.frostEdge??f.frostEdge),(a||!e.surface)&&(e.surface=getComputedStyle(e.canvas).getPropertyValue("--glass-surface").trim()||f.surface),H(n.surface,e.surface.startsWith("#")?e.surface:f.surface),n.lensOn=i.visible===!1?0:1,n.fgHide=s.fgUnderLens??0,e.lensX=i.x,e.lensY=i.y,e.lensHx=i.visible===!1?0:i.hx*i.stretchX,e.lensHy=i.visible===!1?0:i.hy*i.stretchY,q(e,s),D(e),e.renders++,e.renderMs+=performance.now()-r}let B=0;function G(e){var h;L=0;const a=B?Math.min((e-B)/1e3,1/30):1/60;B=e;const r=d.active?1:0,s=d.mix;d.mix=C.matches?r:d.mix+(r-d.mix)*Math.min(1,a*6),Math.abs(d.mix-r)<.002&&(d.mix=r);const l=d.moved||d.mix!==s;d.moved=!1;let f=d.mix!==r;for(const u of w){const i=u.spec(),n=((h=i.step)==null?void 0:h.call(i,a,C.matches))??!1;if(n&&(f=!0),!u.visible)continue;const E=$(u,i,a,C.matches);if(E.moving&&(f=!0),n||u.dirty||i.alwaysRender){const T=u.dirty;u.dirty=!1,j(u,T),i.alwaysRender&&(f=!0)}else if(l&&u.devW>0){const T=u.spec();(T.cursorLight&&q(u,T)||E.changed)&&D(u)}else E.changed&&u.devW>0&&D(u)}f?L=requestAnimationFrame(G):B=0}return v(),{async createView(e,a){const r={canvas:e,ctx:e.getContext("2d",{willReadFrequently:!1}),spec:a,bgCanvas:Y(),fgCanvas:Y(),bgTex:null,fgTex:null,u:ae(),devW:0,devH:0,dpr:0,dirty:!0,visible:!0,surface:"",lensX:0,lensY:0,aim:9999,lensHx:0,lensHy:0,light:{glow:{x:0,v:0},x:0,y:0,press:!1,key:!1},renders:0,renderMs:0};return w.add(r),_.observe(e),k(r,a()),v(),{invalidate:()=>{r.dirty=!0,v()},stats:()=>({renders:r.renders,ms:r.renderMs}),dispose:()=>{w.delete(r),_.unobserve(e),t.deleteTexture(r.bgTex),t.deleteTexture(r.fgTex)}}}}}let K=null;function ue(){return K??(K=ne()),K}export{ue as getGlassRuntime};
