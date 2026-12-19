# monggeul-weather

몽글몽글 배경화면 펫 RPG가 읽는 지역 날씨 파일(`data/weather.json`)을 만드는 저장소예요.

- GitHub Actions가 기상청 단기예보를 3시간마다 받아 23개 도시의 시간별 하늘·강수·기온을 저장해요.
- 앱은 `https://raw.githubusercontent.com/iback0714-eyes/monggeul-weather/main/data/weather.json` 을 3시간마다 받아요.
- 기상청 키는 저장소 Secret `KMA_SERVICE_KEY` 에만 있어요 (앱에는 없음).
- 지역 id는 앱 `WeatherStore.REGIONS` 와 같아야 해요.
