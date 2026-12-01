const path=require('path');
const shared=require('../live-panorama/webpack.config.js');
module.exports={...shared,entry:path.resolve(__dirname,'index.tsx'),devServer:{...shared.devServer,port:5192}};
