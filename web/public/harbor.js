(() => {
  let seed = 81
  const random = () => (seed = seed * 16807 % 2147483647) / 2147483647
  const many = (count, paint) => Array.from({length: count}, (_, index) => paint(index)).join('')
  const box = (left, top, width, height, fill = 'none') =>
    `<rect x="${left}" y="${top}" width="${width}" height="${height}" fill="${fill}"/>`
  const sea = many(990, () => {
    const left = Math.floor(random() * 800)
    const top = 627 + Math.round(random() * 191)
    return `<path d="M${left} ${top}l${Math.floor(random() * (top - 590) / 3)} -1" stroke="${random() > .54 ? '#f1fbff' : '#2962bd'}" opacity="${.12 + random() * .45}"/>`
  })
  const skyline = many(86, index => {
    const height = 9 + Math.round(random() ** 3 * 50)
    return box(index * 10, 627 - height, 6 + Math.round(random() * 13), height, '#aacbf0')
  })
  const cargo = many(16, index => {
    const left = -19 + index % 4 * 52
    const top = 554 + Math.floor(index / 4) * 20
    if (index === 3 || index === 0 || index === 7) return ''
    const color = ['#afcbff', '#74a7f1', '#487ed2', '#cde5ff'][Math.floor(random() * 4)]
    return box(left, top, 51, 19, color) + box(left + 2, top + 2, 47, 15, 'url(#ribs)')
  })
  const cables = many(7, index => `<path d="M${727 + index * 4} 418v82"/>`)
  document.querySelector('#harbor').innerHTML = `
  <svg viewBox="0 0 800 820" preserveAspectRatio="none" width="100%" height="100%" fill="none" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <pattern id="ribs" width="3" height="5" patternUnits="userSpaceOnUse"><path d="M1 0v5" stroke="#2555a9" stroke-width=".8"/></pattern>
      <pattern id="hatch" width="4" height="4" patternUnits="userSpaceOnUse"><path d="M0 4 4 0" stroke="#c2e0ff" stroke-width=".65"/></pattern>
      <linearGradient id="ocean" x2="0" y2="1"><stop stop-color="#dbeefe"/><stop offset=".8" stop-color="#8dbbf2"/><stop offset="1" stop-color="#83b0eb"/></linearGradient>
      <g id="crane" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round">
        <path d="M707 617l12-190h12l-7 190zm58 0-24-190h9l32 190z" fill="currentColor"/>
        <path d="M713 610l45-125m13 126-44-126m-8 17h37m-41 66h51m-45-132 14-93 10 87m-23-12 14-62 8 63M576 416l159-72 116 74M637 416l97-58 100 59M576 421l273-2"/>
        <path d="M729 361v-19h12v20zm-13 72h38v8h-38zm-134-18h263v11H582z" fill="currentColor"/>
        <path d="M590 411H846m-257 17h244m-235 1v15h19v-15m-13 16v66m8-66v66m-16 2h25M733 338v-13m5 13v-5"/>
        <path d="M590 418h257" stroke="#dae9fc"/>
        <path d="M689 615h105m-80-16h53m-63 5h74M718 497h45v7h-45z" stroke-width="4"/>
        ${cables}
      </g>
      <path id="gull" d="M0 0Q9-3 16 5 25-5 37-4 24-2 17 9 10 2 0 0" fill="#2756a0"/>
    </defs>
    <g stroke="white" opacity=".59" stroke-width="1.2">
      ${many(44, () => `<path d="M${Math.round(random()*860)-60} ${Math.floor(214+random()*330)}h${Math.round(random()*120)}"/>`)}
      <path d="M-5 269q31-26 50-7 13-11 29 2 11-4 27 6h54M0 374h35q18-24 38-12 23-35 61 1 17-5 31 11h80M602 252h62q18-16 42-10 17-35 54-10 26-14 51 18"/>
    </g>
    <use href="#gull" transform="translate(48 178) rotate(-9) scale(.92)"/>
    <use href="#gull" transform="translate(88 150) rotate(17) scale(.64)"/>
    <use href="#gull" transform="translate(97 194) rotate(-7) scale(.45)"/>
    <use href="#gull" transform="translate(695 295) rotate(-13) scale(.53)"/>
    <use href="#gull" transform="translate(726 270) rotate(12) scale(.34)"/>
    <g opacity=".74" stroke="#95b9ea">${skyline}</g>
    <use href="#crane" color="#7fa8e0" transform="translate(288 224) scale(.63)"/>
    <use href="#crane" color="#6898d8" transform="translate(212 140) scale(.76)"/>
    <use href="#crane" color="#386bb9" transform="translate(18 -5) scale(1.01)"/>
    <g stroke="#497bc4" fill="#82abe2">
      <path d="M508 609h300v22H508z"/>
      ${many(10, index => box(608 + 22 * index, 597 - index % 3 * 12, 22, 12 + index % 3 * 12, '#6698d7'))}
    </g>
    ${box(0, 627, 800, 193, 'url(#ocean)')}
    <g stroke-width=".95">${sea}</g>
    <g transform="translate(-16 176) scale(.66 .79) rotate(-2 0 625)" stroke="#225198" stroke-width="1.45">
      <path d="M0 629V506h15V489h39v129" fill="#cce4ff"/>
      <path d="M9 499h52v9H9zm0 25h45m-45 9h45M21 487v-35m0 2 26 35m-35-20h30m-15 0v-30m4 30v-21m-14 32h21m9 9v-12" stroke-width="2"/>
      ${many(6, index => box(13 + index * 8, 501, 4, 4, '#20549c'))}
      ${many(4, index => box(15 + index * 9, 515, 4, 4, '#20549c'))}
      ${cargo}
      <path d="M190 610v-29m-8 12h15m-23 16 15-21 13 18m-15-7h-18v13m-32-1v-9h27v9M0 608h143l15-7h75" />
      <path d="M0 615h137l24-8h83q-35 24-45 52H0z" fill="#295da9"/>
      <path d="M0 620h144l21-8h65q-20 16-30 37H0z" fill="url(#hatch)" stroke="none"/>
      <path d="M0 648h202m-60-30 82-4m-180 8h22" stroke="#cde5ff" stroke-width="2"/>
      <circle cx="204" cy="620" r="3" fill="#cde5ff"/>
      <text x="144" y="633" font-size="8" letter-spacing="1.6" font-family="Arial" fill="#e1eeff" stroke="none">PACIFIC</text>
    </g>
    <g stroke="#1e57ac" opacity=".69">${many(86, () => `<path d="M${Math.floor(random()*194)} ${694+Math.round(random()**2*72)}h${Math.floor(random()*52)}"/>`)}</g>
    <g stroke="#f2faff" opacity=".83"><path d="M-10 698h206l17-4h26m-73 8h72m-37-4h78m249-49h251m-79 10h118"/></g>
  </svg>`
})()
