/* =============================================================
 * bootstrap3-typeahead.js v4.0.2
 * https://github.com/bassjobsen/Bootstrap-3-Typeahead
 * =============================================================
 * Original written by @mdo and @fat
 * =============================================================
 * Copyright 2014 Bass Jobsen @bassjobsen
 *
 * Licensed under the Apache License, Version 2.0 (the 'License');
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an 'AS IS' BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 * ============================================================ */
 (function(root,factory){"use strict";if(typeof module!=="undefined"&&module.exports){module.exports=factory(require("jquery"))}else if(typeof define==="function"&&define.amd){define(["jquery"],function($){return factory($)})}else{factory(root.jQuery)}})(this,function($){"use strict";var Typeahead=function(element,options){this.$element=$(element);this.options=$.extend({},$.fn.typeahead.defaults,options);this.matcher=this.options.matcher||this.matcher;this.sorter=this.options.sorter||this.sorter;this.select=this.options.select||this.select;this.autoSelect=typeof this.options.autoSelect=="boolean"?this.options.autoSelect:true;this.highlighter=this.options.highlighter||this.highlighter;this.render=this.options.render||this.render;this.updater=this.options.updater||this.updater;this.displayText=this.options.displayText||this.displayText;this.source=this.options.source;this.delay=this.options.delay;this.$menu=$(this.options.menu);this.$appendTo=this.options.appendTo?$(this.options.appendTo):null;this.fitToElement=typeof this.options.fitToElement=="boolean"?this.options.fitToElement:false;this.shown=false;this.listen();this.showHintOnFocus=typeof this.options.showHintOnFocus=="boolean"||this.options.showHintOnFocus==="all"?this.options.showHintOnFocus:false;this.afterSelect=this.options.afterSelect;this.addItem=false;this.value=this.$element.val()||this.$element.text()};Typeahead.prototype={constructor:Typeahead,select:function(){var val=this.$menu.find(".active").data("value");this.$element.data("active",val);if(this.autoSelect||val){var newVal=this.updater(val);if(!newVal){newVal=""}this.$element.val(this.displayText(newVal)||newVal).text(this.displayText(newVal)||newVal).change();this.afterSelect(newVal)}return this.hide()},updater:function(item){return item},setSource:function(source){this.source=source},show:function(){var pos=$.extend({},this.$element.position(),{height:this.$element[0].offsetHeight});var scrollHeight=typeof this.options.scrollHeight=="function"?this.options.scrollHeight.call():this.options.scrollHeight;var element;if(this.shown){element=this.$menu}else if(this.$appendTo){element=this.$menu.appendTo(this.$appendTo);this.hasSameParent=this.$appendTo.is(this.$element.parent())}else{element=this.$menu.insertAfter(this.$element);this.hasSameParent=true}if(!this.hasSameParent){element.css("position","fixed");var offset=this.$element.offset();pos.top=offset.top;pos.left=offset.left}var dropup=$(element).parent().hasClass("dropup");var newTop=dropup?"auto":pos.top+pos.height+scrollHeight;var right=$(element).hasClass("dropdown-menu-right");var newLeft=right?"auto":pos.left;element.css({top:newTop,left:newLeft}).show();if(this.options.fitToElement===true){element.css("width",this.$element.outerWidth()+"px")}this.shown=true;return this},hide:function(){this.$menu.hide();this.shown=false;return this},lookup:function(query){var items;if(typeof query!="undefined"&&query!==null){this.query=query}else{this.query=this.$element.val()||this.$element.text()||""}if(this.query.length<this.options.minLength&&!this.options.showHintOnFocus){return this.shown?this.hide():this}var worker=$.proxy(function(){if($.isFunction(this.source)){this.source(this.query,$.proxy(this.process,this))}else if(this.source){this.process(this.source)}},this);clearTimeout(this.lookupWorker);this.lookupWorker=setTimeout(worker,this.delay)},process:function(items){var that=this;items=$.grep(items,function(item){return that.matcher(item)});items=this.sorter(items);if(!items.length&&!this.options.addItem){return this.shown?this.hide():this}if(items.length>0){this.$element.data("active",items[0])}else{this.$element.data("active",null)}if(this.options.addItem){items.push(this.options.addItem)}if(this.options.items=="all"){return this.render(items).show()}else{return this.render(items.slice(0,this.options.items)).show()}},matcher:function(item){var it=this.displayText(item);return~it.toLowerCase().indexOf(this.query.toLowerCase())},sorter:function(items){var beginswith=[];var caseSensitive=[];var caseInsensitive=[];var item;while(item=items.shift()){var it=this.displayText(item);if(!it.toLowerCase().indexOf(this.query.toLowerCase()))beginswith.push(item);else if(~it.indexOf(this.query))caseSensitive.push(item);else caseInsensitive.push(item)}return beginswith.concat(caseSensitive,caseInsensitive)},highlighter:function(item){var html=$("<div></div>");var query=this.query;var i=item.toLowerCase().indexOf(query.toLowerCase());var len=query.length;var leftPart;var middlePart;var rightPart;var strong;if(len===0){return html.text(item).html()}while(i>-1){leftPart=item.substr(0,i);middlePart=item.substr(i,len);rightPart=item.substr(i+len);strong=$("<strong></strong>").text(middlePart);html.append(document.createTextNode(leftPart)).append(strong);item=rightPart;i=item.toLowerCase().indexOf(query.toLowerCase())}return html.append(document.createTextNode(item)).html()},render:function(items){var that=this;var self=this;var activeFound=false;var data=[];var _category=that.options.separator;$.each(items,function(key,value){if(key>0&&value[_category]!==items[key-1][_category]){data.push({__type:"divider"})}if(value[_category]&&(key===0||value[_category]!==items[key-1][_category])){data.push({__type:"category",name:value[_category]})}data.push(value)});items=$(data).map(function(i,item){if((item.__type||false)=="category"){return $(that.options.headerHtml).text(item.name)[0]}if((item.__type||false)=="divider"){return $(that.options.headerDivider)[0]}var text=self.displayText(item);i=$(that.options.item).data("value",item);i.find("a").html(that.highlighter(text,item));if(text==self.$element.val()){i.addClass("active");self.$element.data("active",item);activeFound=true}return i[0]});if(this.autoSelect&&!activeFound){items.filter(":not(.dropdown-header)").first().addClass("active");this.$element.data("active",items.first().data("value"))}this.$menu.html(items);return this},displayText:function(item){return typeof item!=="undefined"&&typeof item.name!="undefined"&&item.name||item},next:function(event){var active=this.$menu.find(".active").removeClass("active");var next=active.next();if(!next.length){next=$(this.$menu.find("li")[0])}next.addClass("active")},prev:function(event){var active=this.$menu.find(".active").removeClass("active");var prev=active.prev();if(!prev.length){prev=this.$menu.find("li").last()}prev.addClass("active")},listen:function(){this.$element.on("focus",$.proxy(this.focus,this)).on("blur",$.proxy(this.blur,this)).on("keypress",$.proxy(this.keypress,this)).on("input",$.proxy(this.input,this)).on("keyup",$.proxy(this.keyup,this));if(this.eventSupported("keydown")){this.$element.on("keydown",$.proxy(this.keydown,this))}this.$menu.on("click",$.proxy(this.click,this)).on("mouseenter","li",$.proxy(this.mouseenter,this)).on("mouseleave","li",$.proxy(this.mouseleave,this)).on("mousedown",$.proxy(this.mousedown,this))},destroy:function(){this.$element.data("typeahead",null);this.$element.data("active",null);this.$element.off("focus").off("blur").off("keypress").off("input").off("keyup");if(this.eventSupported("keydown")){this.$element.off("keydown")}this.$menu.remove();this.destroyed=true},eventSupported:function(eventName){var isSupported=eventName in this.$element;if(!isSupported){this.$element.setAttribute(eventName,"return;");isSupported=typeof this.$element[eventName]==="function"}return isSupported},move:function(e){if(!this.shown)return;switch(e.keyCode){case 9:case 13:case 27:e.preventDefault();break;case 38:if(e.shiftKey)return;e.preventDefault();this.prev();break;case 40:if(e.shiftKey)return;e.preventDefault();this.next();break}},keydown:function(e){this.suppressKeyPressRepeat=~$.inArray(e.keyCode,[40,38,9,13,27]);if(!this.shown&&e.keyCode==40){this.lookup()}else{this.move(e)}},keypress:function(e){if(this.suppressKeyPressRepeat)return;this.move(e)},input:function(e){var currentValue=this.$element.val()||this.$element.text();if(this.value!==currentValue){this.value=currentValue;this.lookup()}},keyup:function(e){if(this.destroyed){return}switch(e.keyCode){case 40:case 38:case 16:case 17:case 18:break;case 9:case 13:if(!this.shown)return;this.select();break;case 27:if(!this.shown)return;this.hide();break}},focus:function(e){if(!this.focused){this.focused=true;if(this.options.showHintOnFocus&&this.skipShowHintOnFocus!==true){if(this.options.showHintOnFocus==="all"){this.lookup("")}else{this.lookup()}}}if(this.skipShowHintOnFocus){this.skipShowHintOnFocus=false}},blur:function(e){if(!this.mousedover&&!this.mouseddown&&this.shown){this.hide();this.focused=false}else if(this.mouseddown){this.skipShowHintOnFocus=true;this.$element.focus();this.mouseddown=false}},click:function(e){e.preventDefault();this.skipShowHintOnFocus=true;this.select();this.$element.focus();this.hide()},mouseenter:function(e){this.mousedover=true;this.$menu.find(".active").removeClass("active");$(e.currentTarget).addClass("active")},mouseleave:function(e){this.mousedover=false;if(!this.focused&&this.shown)this.hide()},mousedown:function(e){this.mouseddown=true;this.$menu.one("mouseup",function(e){this.mouseddown=false}.bind(this))}};var old=$.fn.typeahead;$.fn.typeahead=function(option){var arg=arguments;if(typeof option=="string"&&option=="getActive"){return this.data("active")}return this.each(function(){var $this=$(this);var data=$this.data("typeahead");var options=typeof option=="object"&&option;if(!data)$this.data("typeahead",data=new Typeahead(this,options));if(typeof option=="string"&&data[option]){if(arg.length>1){data[option].apply(data,Array.prototype.slice.call(arg,1))}else{data[option]()}}})};$.fn.typeahead.defaults={source:[],items:8,menu:'<ul class="typeahead dropdown-menu" role="listbox"></ul>',item:'<li><a class="dropdown-item" href="#" role="option"></a></li>',minLength:1,scrollHeight:0,autoSelect:true,afterSelect:$.noop,addItem:false,delay:0,separator:"category",headerHtml:'<li class="dropdown-header"></li>',headerDivider:'<li class="divider" role="separator"></li>'};$.fn.typeahead.Constructor=Typeahead;$.fn.typeahead.noConflict=function(){$.fn.typeahead=old;return this};$(document).on("focus.typeahead.data-api",'[data-provide="typeahead"]',function(e){var $this=$(this);if($this.data("typeahead"))return;$this.typeahead($this.data())})});
/*!
  * jQuery Form Plugin
  * version: 4.6.1
  * Requires jQuery v1.7.2 or later
  * Project repository: https://github.com/jquery-form/form

  * Copyright 2017 Kevin Morris
  * Copyright 2006 M. Alsup

  * Dual licensed under the LGPL-2.1+ or MIT licenses
  * https://github.com/jquery-form/form#license

  * This library is free software; you can redistribute it and/or
  * modify it under the terms of the GNU Lesser General Public
  * License as published by the Free Software Foundation; either
  * version 2.1 of the License, or (at your option) any later version.
  * This library is distributed in the hope that it will be useful,
  * but WITHOUT ANY WARRANTY; without even the implied warranty of
  * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
  * Lesser General Public License for more details.
  */
 !function(e){"function"==typeof define&&define.amd?define(["jquery"],function(t){e(t,window)}):"object"==typeof module&&module.exports?module.exports=function(t,r){return void 0===r&&(r="undefined"!=typeof window?require("jquery"):require("jquery")(t)),e(r,t||("undefined"!=typeof window?window:void 0)),r}:e(jQuery,window)}(function(e,t){"use strict";var r=t,n=r.document,a=r.navigator,o=r.Element,i=r.FormData,u=["HTMLFormElement","HTMLElement","Element","Node"],s=n.createElement("form");function c(e){for(var t=0;t<u.length;t++){var n=r[u[t]],a=n&&Object.getOwnPropertyDescriptor(n.prototype,e);if(a)return a}return null}function l(e,t){var r=c(t);try{return r.get.call(e)}catch(r){return e[t]}}function f(e,t){var r=c(t);return(r?r.value:s[t]).apply(e,Array.prototype.slice.call(arguments,2))}function d(e){var t=l(e,"tagName");return"string"==typeof t?t.toLowerCase():""}function p(e){return"function"==typeof e.matches?e.matches(":disabled"):!!e.disabled}function m(e){return 1===l(e,"nodeType")}function v(e){if(e.parentNode!==l(e,"parentNode"))throw new Error('jquery.form: a form control named "parentNode" hides the form\'s parentNode; rename the control')}function h(e,t){for(var r=e;r;r=l(r,"parentNode"))if(t.indexOf(d(r))>=0)return r;return null}var g="jqFormSubmitter";function y(e,t,r){try{e[t]=r}catch(e){}}function b(e,t){var r=e[t],n=l(e,"elements");return n&&r&&n.namedItem(t)===r?void 0:r}function x(t,r,n,a){e.data(t,g,{el:r,x:n,y:a}),y(t,"clk",r),"image"===r.type&&(y(t,"clk_x",n),y(t,"clk_y",a)),setTimeout(function(){e.data(t,g,null),y(t,"clk",null),y(t,"clk_x",null),y(t,"clk_y",null)},100)}function j(t){var r=h(t.target,["button","input"]);if(r&&("submit"===r.type||"image"===r.type)){var n=r.form;if(n){var a="image"===r.type?function(t,r){if(void 0!==t.offsetX)return[t.offsetX,t.offsetY];if("function"==typeof e.fn.offset){var n=e(r).offset();return[t.pageX-n.left,t.pageY-n.top]}return[t.pageX-r.offsetLeft,t.pageY-r.offsetTop]}(t,r):[];x(n,r,a[0],a[1])}}}function T(t){if(!t)return null;var r=e.data(t,g);if(r)return r;var n=b(t,"clk");return n?{el:n,x:b(t,"clk_x"),y:b(t,"clk_y")}:null}function w(){if(e.fn.ajaxSubmit.debug){var t="[jquery.form] "+Array.prototype.join.call(arguments,"");r.console&&r.console.log?r.console.log(t):r.opera&&r.opera.postError&&r.opera.postError(t)}}var S={};function F(t,n){e.fn.ajaxSubmit.debug&&!S[t]&&(S[t]=!0,r.console&&"function"==typeof r.console.warn&&r.console.warn("[jquery.form] "+n+" (removed in 5.0)"))}function E(e){(function(e){var t=String(e).split("."),r=Number(t[0]);return r<3||3===r&&Number(t[1])<5})(e)&&F("jquery","support for jQuery "+e+" is deprecated, 5.0 needs jQuery 3.5 or later")}function D(e,t,r,n){if("string"!=typeof e&&!1!==e)return e;var a={url:e,data:t,dataType:r};return"function"==typeof n&&(a.success=n),a}function k(e,t,r,n){return"function"==typeof e?{success:e}:void 0===(e=D(e,t,r,n))?{}:!1===e.url||""===e.url?function(e){var t={};for(var r in e)"url"!==r&&Object.prototype.hasOwnProperty.call(e,r)&&(t[r]=e[r]);return t}(e):e}function q(e,t){for(var r=0;r<t.length;r++)void 0!==t[r].context&&(e.context=t[r].context);return e}function A(t,r){return"string"!=typeof t?e(t):/^\s*</.test(t)?(w("ignoring HTML given as a selector: ",t),e([])):e(r||n).find(t)}function O(t,r){if(!t.isDefaultPrevented()){t.preventDefault();var n=h(t.target,["form"]);!function(e,t){var r=e.originalEvent&&e.originalEvent.submitter;r&&!T(t)&&x(t,r,0,0)}(t,n),e(n).ajaxSubmit(r)}}function L(e){O(e,e.data)}function M(e){v(this),j(e)}function C(t,a){var o;return void 0===t.selector&&"function"==typeof(o=r.console||{}).warn&&o.warn('[jquery.form] delegation: true binds every form on the page on jQuery 3 and later; pass a selector instead, e.g. delegation: "form.ajax"'),e(n).off("submit.form-plugin",t.selector,L).off("click.form-plugin",t.selector,M).on("submit.form-plugin",t.selector,a,L).on("click.form-plugin",t.selector,a,M),t}function N(t,n){if(!m(t))return null;if(r.Element&&o.prototype.closest)return o.prototype.closest.call(t,n);for(var a=t;a&&m(a);a=l(a,"parentNode"))if(e(a).is(n))return a;return null}var I={};function $(t){var r=I["s"+t];r&&(e(n).off("submit.form-plugin",r.submit).off("click.form-plugin",r.click),delete I["s"+t])}var P={};function X(t,r,a,o){return E(e.fn.jquery),"string"==typeof(t=D(t,r,a,o)||{}).delegation?function(t,r,a){if(!r)throw new Error("jquery.form: delegation needs a selector, or true");var o={submit:function(e){N(e.target,r)&&O(e,a)},click:function(e){N(e.target,r)&&j(e)}};return $(r),I["s"+r]=o,e(n).on("submit.form-plugin",o.submit).on("click.form-plugin",o.click),t}(this,t.delegation,t):(t.delegation=t.delegation&&"function"==typeof e.fn.on,t.delegation||0!==this.length?t.delegation?C(this,t):(t.beforeFormUnbind&&t.beforeFormUnbind(this,t),this.ajaxFormUnbind(P).on("submit.form-plugin",t,L).on("click.form-plugin",t,M)):function(t,r){var n={s:t.selector,c:t.context};return!e.isReady&&n.s?(w("DOM not ready, queuing ajaxForm"),F("queue",'queuing ajaxForm until the DOM is ready is deprecated, call ajaxForm inside $(fn) or use delegation: "<selector>"'),e(function(){e(n.s,n.c).ajaxForm(r)}),t):(w("terminating; zero elements found by selector"+(e.isReady?"":" (DOM not ready)")),t)}(this,t))}function H(t){return"string"==typeof t?($(t),this):(t!==P&&(I={},e(n).off("submit.form-plugin click.form-plugin")),this.off("submit.form-plugin click.form-plugin"))}function R(t,r){if(!m(t))return e(t).attr(r);var n=f(t,"getAttribute",r);return null===n?void 0:n}var z=/\r\n|\r|\n/g,U=/\r/g,V=/^(?:fieldset|object|output)$/;function W(t){if("select"===d(t))return function(e){var t=e.selectedIndex;if(t<0)return null;for(var r=[],n=e.options,a="select-one"===e.type,o=a?t+1:n.length,i=a?t:0;i<o;i++){var u=n[i];if(u.selected&&!p(u)){var s=u.value;if(s||(s=u.attributes&&u.attributes.value&&!u.attributes.value.specified?u.text:u.value),a)return s;r.push(s)}}return r}(t);var r=e(t).val(),n=t.value;return"string"==typeof n&&n.replace(U,"")===r&&(r=n),r.replace(z,"\r\n")}function B(e,t){var r,n;return(void 0===t||t)&&!function(e,t){var r=e.type;return!(!e.name||p(e)||"reset"===r||"button"===r||("checkbox"===r||"radio"===r?!e.checked:"submit"===r||"image"===r?e.form&&t!==e:"select"===d(e)&&-1===e.selectedIndex))}(e,(r=e.form,n=T(r),n?n.el:null))?null:W(e)}function Q(){e.fieldValue!==B&&F("fieldValue-override","replacing $.fieldValue to change what is serialized is deprecated, use jQuery valHooks")}var _=/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|([^\uD800-\uDBFF]|^)([\uDC00-\uDFFF])/g;function K(e){return"string"==typeof e?e.replace(_,function(e,t){return(t||"")+"�"}):e}function Y(e,t,r){Object.defineProperty(e,t,{value:r,enumerable:!0,writable:!0,configurable:!0})}function G(e){var t=Array.isArray(e);if(!t&&"[object Object]"!==Object.prototype.toString.call(e))return K(e);var r=t?[]:{},n=!1;if(t)for(var a=0;a<e.length;a++)r[a]=G(e[a]),n=n||r[a]!==e[a];else for(var o in e){var i=K(o),u=G(e[o]);n=n||i!==o||u!==e[o],Y(r,i,u)}return n?r:e}function J(t,r){return e.param(function(t){return e.map(t,function(e){var t="file"===e.type&&"string"!=typeof e.value?e.value.name:e.value,r=K(e.name);return t=K(t),r===e.name&&t===e.value?e:{name:r,value:t}})}(t),r).replace(/%20/g,"+")}function Z(t){var r=e;function n(e,t){var n=R(e,"id"),o=l(e,"elements");(t||void 0===o)&&(o=m(e)?f(e,"getElementsByTagName","*"):e.getElementsByTagName("*")),o=r.makeArray(o);var i="form"===d(e)?e:null;return t&&i&&(o=function(e,t){return r.grep(e,function(e){return void 0===e.form||e.form===t})}(o,i)),n&&(t||/(Edge|Trident)\//.test(a.userAgent))&&(o=o.concat(function(e,t,n){return r(":input[form]").filter(function(){return this.getAttribute("form")===e&&(!n||this.form===n)&&r.inArray(this,t)<0}).get()}(n,o,i))),o}function o(e){var n=e.name,a=r.fieldValue(e,!0);if(a&&a.constructor===Array)return r.map(a,function(e){return{name:n,value:e}});if(t.fileapi&&"file"===e.type){var o=e.files;return o.length?r.map(o,function(t){return{name:n,value:t,type:e.type}}):[{name:n,value:"",type:e.type}]}return null==a?null:[{name:n,value:a,type:e.type,required:e.required}]}function i(e,t,n){var a=t.name,o={name:a,value:r(t).val()};return n&&(o.type=n),[o,{name:a+".x",value:e.x},{name:a+".y",value:e.y}]}function u(e,t,r,n){if(r.name&&!p(r)&&!V.test(d(r))){var a=n&&"image"===r.type&&T(t);if(a)a.el===r&&e.fields.push.apply(e.fields,i(a,r,r.type));else{var u=o(r);u&&(e.controls.push(r),e.fields.push.apply(e.fields,u))}}}return{controlsOf:n,fieldsOf:o,collect:function(e,t,a){var o={fields:[],controls:[]};if(!e)return o;Q();var s=n(e,t);"function"==typeof a&&(s=r.map(s,a));for(var c=0;c<s.length;c++)u(o,e,s[c],t);return t||function(e,t){var n=T(t),a=n&&r(n.el)[0];a&&a.name&&!p(a)&&"image"===a.type&&e.fields.push.apply(e.fields,i(n,a))}(o,e),o}}}var ee=e;function te(e,t){var r,n,a=ee.param(G(e),t),o=a?a.split("&"):[],i=o.length,u=[];for(r=0;r<i;r++)o[r]=o[r].replace(/\+/g," "),n=o[r].split("="),u.push([decodeURIComponent(n[0]),decodeURIComponent(n[1])]);return u}function re(e){for(var t=e.options,r=e.fields,n=new i,a=0;a<r.length;a++)n.append(r[a].name,r[a].value);if(t.extraData){var o=te(t.extraData,e.traditional);for(a=0;a<o.length;a++)n.append(o[a][0],o[a][1])}t.data=null;var u=ee.extend(!0,{},ee.ajaxSettings,t,{contentType:!1,processData:!1,cache:!1,type:e.method||"POST"});if(q(u,[ee.ajaxSettings,t]),t.uploadProgress){var s=u.xhr;u.xhr=function(){var e=s.call(this);return e.upload&&e.upload.addEventListener("progress",function(e){var r=0,n=void 0!==e.loaded?e.loaded:e.position,a=e.total;e.lengthComputable&&(r=Math.ceil(n/a*100)),t.uploadProgress(e,n,a,r)},!1),e}}u.data=null;var c=u.beforeSend;return u.beforeSend=function(e,r){return t.formData?r.data=t.formData:r.data=n,c?c.call(this,e,r):void 0},ee.ajax(u)}function ne(e){return ee.ajax(e.options)}var ae=e,oe=["action","target","method","enctype","encoding"],ie=Object.prototype.hasOwnProperty;function ue(e){return/^get$/i.test(e)}function se(e,t){var r=function(e){var t={},r=T(e),n=r&&r.el;return n&&n.name&&!p(n)&&(t[n.name]=n.value,"image"===n.type&&(t[n.name+".x"]=r.x,t[n.name+".y"]=r.y)),t}(t);for(var n in r)e.extraData=e.extraData||{},e.extraData[K(n)]=K(r[n])}function ce(e,t,a,o){var i,u,s,c=ae("meta[name=csrf-token]").attr("content"),l=ae("meta[name=csrf-param]").attr("content"),f=!ue(a)&&(!a||/post/i.test(a)||/post/i.test(o.property(t,"method")));l&&c&&f&&(i=e.url,u=n.createElement("a"),s=n.createElement("a"),u.href=r.location.href,s.href=i,s.href=s.href,u.protocol+"//"+u.host==s.protocol+"//"+s.host)&&(e.extraData=e.extraData||{},e.extraData[l]=c)}function le(e,t,r){f(e,"setAttribute",t,r)}var fe=e;function de(e){var t=null;try{e.contentWindow&&(t=e.contentWindow.document)}catch(e){w("cannot get iframe.contentWindow document: "+e)}if(t)return t;try{t=e.contentDocument?e.contentDocument:e.document}catch(r){w("cannot get iframe.contentDocument: "+r),t=e.document}return t}function pe(e,t){e.status=Number(t.getAttribute("status"))||e.status,e.statusText=t.getAttribute("statusText")||e.statusText}function me(e,t,n,a){var o,i,u="success";try{var s=/^xml$/i.test(n.dataType)||e.XMLDocument||fe.isXMLDoc(e);if(w("isXml="+s),!s&&r.opera&&(null===e.body||!e.body.innerHTML)&&a())return null;!function(e,t,r,n){var a=e.body?e.body:e.documentElement;t.responseText=a?a.innerHTML:null,t.responseXML=e.XMLDocument?e.XMLDocument:e,n&&(r.dataType="xml"),t.getResponseHeader=function(e){return{"content-type":r.dataType&&r.dataType.toLowerCase()}[e.toLowerCase()]},a&&pe(t,a)}(e,t,n,s);var c=(n.dataType||"").toLowerCase();!function(e,t,r,n){var a=/(json|script|text)/.test(r);if(a||n.textarea){var o=e.getElementsByTagName("textarea")[0];if(o)t.responseText=o.value,pe(t,o);else if(a){var i=e.getElementsByTagName("pre")[0],u=e.getElementsByTagName("body")[0];i?t.responseText=i.textContent?i.textContent:i.innerText:u&&(t.responseText=u.textContent?u.textContent:u.innerText)}}}(e,t,c,n);try{o=function(e,t,r){var n=e.getResponseHeader("content-type")||"",a=("xml"===t||!t)&&n.indexOf("xml")>=0,o=a?e.responseXML:e.responseText;return a&&"parsererror"===o.documentElement.nodeName&&fe.error&&fe.error("parsererror"),r&&r.dataFilter&&(o=r.dataFilter(o,t)),"string"==typeof o&&(("json"===t||!t)&&n.indexOf("json")>=0?o=JSON.parse(o):"script"===t&&fe.globalEval(o)),o}(t,c,n)}catch(e){u="parsererror",t.error=i=e||u}}catch(e){w("error caught: ",e),u="error",t.error=i=e}return{status:u,data:o,errMsg:i}}var ve=e;function he(e,t){var r,n,a,o=ve.Deferred(),i={aborted:0,responseText:null,responseXML:null,status:0,statusText:"n/a",getAllResponseHeaders:function(){},getResponseHeader:function(){},setRequestHeader:function(){},abort:function(e){s(e,[i,"aborted",e])}};function u(){return i.aborted||a}function s(n,a,s){var c=s||("timeout"===n?"timeout":"aborted");u()||(w("aborting upload... "+c),i.aborted=1,t.stop(),i.error=c,e.error&&e.error.call(e.context,i,c,n),o.reject.apply(o,a),r&&ve.event.trigger("ajaxError",[i,e,c]),l(c))}function c(){r&&ve.event.trigger("ajaxComplete",[i,e]),r&&! --ve.active&&ve.event.trigger("ajaxStop")}function l(r){e.complete&&e.complete.call(e.context,i,r),c(),clearTimeout(n),setTimeout(function(){t.release(),i.responseXML=null},100)}function f(t){var n=t.status,u=t.errMsg;if(i.aborted)w("upload aborted");else if(i.status&&!(i.status>=200&&i.status<300||304===i.status)&&("parsererror"===n&&(u=void 0),n="error"),a=!0,"success"!==n)void 0===u&&(u=i.statusText),e.error&&e.error.call(e.context,i,n,u),o.reject(i,n,u),r&&ve.event.trigger("ajaxError",[i,e,u]),l(n);else{var s=function(t){var n;try{e.success.call(e.context,t,"success",i)}catch(e){n={error:e}}return o.resolve(i.responseText,"success",i),r&&ve.event.trigger("ajaxSuccess",[i,e,t]),n}(t.data);if(l(n),s)throw s.error}}return o.abort=function(e){i.abort(e)},{xhr:i,deferred:o,start:function(){return(r=e.global)&&0===ve.active++&&ve.event.trigger("ajaxStart"),e.beforeSend&&!1===e.beforeSend.call(e.context,i,e)?(u()||(a=!0,o.reject(),r&&ve.event.trigger("ajaxError",[i,e,"canceled"]),c()),!1):!i.aborted&&(r&&ve.event.trigger("ajaxSend",[i,e]),!i.aborted)},done:u,abort:s,settle:f,fail:function(e){f({status:"error",errMsg:e})},startTimer:function(t){e.timeout&&(n=setTimeout(t,e.timeout))},stopTimer:function(){clearTimeout(n),n=void 0}}}var ge=e;function ye(e,t){var r=0;function n(e){var n=e.form,a=e.method,o=q(ge.extend(!0,{},ge.ajaxSettings,e.options),[ge.ajaxSettings,e.options]);o.context=o.context||o;var i=l(n,"ownerDocument"),u=ge(h(n,["body"])),s=function(e,t,r){var n,a;if(e.iframeTarget)(a=(n=A(e.iframeTarget,r)).attr("name"))?t=a:(n.attr("name",t),n.each(function(){!function(e,t){try{e.contentWindow&&(e.contentWindow.name=t)}catch(e){}}(this,t)}));else{var o=r.createElement("iframe");o.setAttribute("name",t),o.setAttribute("src",e.iframeSrc),(n=ge(o)).css({position:"absolute",top:"-1000px",left:"-1000px"})}return{$io:n,id:t}}(o,"jqFormIO"+(new Date).getTime()+r++,i),c=s.$io,d=c[0],p=he(o,function(e,t){return{stop:function(){try{t[0].contentWindow.document.execCommand&&t[0].contentWindow.document.execCommand("Stop")}catch(e){}t.attr("src",e.iframeSrc)},release:function(){e.iframeTarget?t.attr("src",e.iframeSrc):t.remove()}}}(o,c)),m=50;if(!p.start())return p.deferred;function v(){try{var e=de(d).readyState;w("state = "+e),e&&"uninitialized"===e.toLowerCase()&&setTimeout(v,50)}catch(e){w("Server abort: ",e," (",e.name,")"),b(2),p.stopTimer()}}function g(){var r=function(e){var t={};return ae.each(oe,function(r,n){t[n]=f(e,"hasAttribute",n)?f(e,"getAttribute",n):null}),t}(n);!function(e,t,r,n,a){var o="multipart/form-data";le(e,"target",t),!r||/post/i.test(r)?le(e,"method","POST"):ue(r)&&!ue(a.property(e,"method"))&&le(e,"method","GET"),le(e,"action",n.url),n.skipEncodingOverride||r&&!/post/i.test(r)||(le(e,"encoding",o),le(e,"enctype",o))}(n,s.id,a,o,t),p.startTimer(function(){b(1)});var l=[];try{!function(e,t,r,n,a){function o(r,n){var o=t.createElement("input");o.type="hidden",o.name=r,a.push(ae(o).val(n).appendTo(e)[0])}if(r)for(var i in r)if(ie.call(r,i))if(ae.isPlainObject(r[i])&&ie.call(r[i],"name")&&ie.call(r[i],"value"))o(K(r[i].name),K(r[i].value));else{var u={};u[i]=r[i];for(var s=te(u,n),c=0;c<s.length;c++)o(s[c][0],s[c][1])}}(n,i,o.extraData,e.traditional,l),o.iframeTarget||c.appendTo(u);var m=i.documentElement;if(d&&ge.contains(m,n)&&!ge.contains(m,d)){var h="jquery.form: the upload frame is not in the document";return void p.abort(h,[p.xhr,"error",h],"error")}!function(e,t){e.attachEvent?e.attachEvent("onload",t):e.addEventListener("load",t,!1)}(d,b),setTimeout(v,15),function(e){try{e.submit()}catch(t){f(e,"submit")}}(n)}finally{!function(e,t){ae.each(oe,function(r,n){null===t[n]?f(e,"removeAttribute",n):le(e,n,t[n])})}(n,r),ge(l).remove()}}function y(){return!! --m&&(w("requeing onLoad callback, DOM not available"),setTimeout(b,250),!0)}function b(e){if(!p.done()){var t=de(d);if(t||(w("cannot access response document"),e=2),1!==e)if(2!==e){if(t.location.href!==o.iframeSrc){!function(e,t){e.detachEvent?e.detachEvent("onload",t):e.removeEventListener("load",t,!1)}(d,b);var r=me(t,p.xhr,o,y);r&&p.settle(r)}}else p.abort("server abort",[p.xhr,"error","server abort"]);else p.abort("timeout",[p.xhr,"timeout"])}}function x(){if(!p.done())try{g()}catch(e){w("upload failed: ",e),p.fail(e)}}return se(o,n),ce(o,n,a,t),o.forceSync?x():setTimeout(x,10),p.deferred}return function(t){var r;return function(t){for(var r=0;r<t.length;r++){var n=ge(t[r]);e?n.prop("disabled",!1):n.removeAttr("disabled")}}(t.controls),t.options.closeKeepAlive?(F("closeKeepAlive","closeKeepAlive works around a Safari 3/4 bug and is deprecated"),ge.get(t.options.closeKeepAlive,function(){r=n(t)})):r=n(t),r}}function be(t,o,i){var u=e;function s(e){return w(e),null}function c(e,t,r){if(t.data){var n="function"==typeof t.data?t.data(e):t.data;if("string"==typeof n){if("json"===t.requestFormat)throw new Error('jquery.form: requestFormat "json" needs object data; a string data option is a query string');return t.extraData=function(e){for(var t=[],r=e.split("&"),n=0;n<r.length;n++)if(r[n]){var a=r[n].indexOf("="),o=a<0?r[n]:r[n].slice(0,a),i=a<0?"":r[n].slice(a+1);t.push({name:f(o),value:f(i)})}return t}(n),n}return t.extraData=n,u.param(G(n),r)}}function l(e,t,r){Object.defineProperty(e,t,{value:r,enumerable:!0,writable:!0,configurable:!0})}function f(e){return decodeURIComponent(e.replace(/\+/g," "))}function d(e){return Array.isArray(e)?e:e?[e]:[]}function p(e,t,r){for(var n=0;n<e.length;n++)e[n].apply(t,r)}return{prepare:function(e,t){e.each(function(){v(this)});var f=e[0],d=t.method||t.type||o.property(f,"method");t=function(e,t,i){var s=t.url||o.property(e,"action"),c="string"==typeof s?s.trim():"";c=c.split("#")[0]||r.location.href.split("#")[0];var l=/(MSIE|Trident)/.test(a.userAgent||"")&&/^https/i.test(n.URL)?"javascript:false":"about:blank";return q(u.extend(!0,{url:c,success:u.ajaxSettings.success,type:i||u.ajaxSettings.type,iframeSrc:l},t),[t])}(f,t,d);var p=d?void 0:t.type,m={};if(e.trigger("form-pre-serialize",[e,t,m]),m.veto)return s("ajaxSubmit: submit vetoed via form-pre-serialize trigger");if(t.beforeSerialize&&!1===t.beforeSerialize(e,t))return s("ajaxSubmit: submit aborted via beforeSerialize callback");var h=t.traditional;void 0===h&&(h=u.ajaxSettings.traditional);var g=i.collect(e[0],t.semantic,t.filtering),y=g.fields,b=g.controls,x=c(y,t,h);return t.beforeSubmit&&!1===t.beforeSubmit(y,e,t)?s("ajaxSubmit: submit aborted via beforeSubmit callback"):(e.trigger("form-submit-validate",[y,e,t,m]),m.veto?s("ajaxSubmit: submit vetoed via form-submit-validate trigger"):(d=function(e,t){var r=e.method||e.type;return e.type=r,r!==t||e.method?r:void 0}(t,p),"json"===t.requestFormat?function(e,t){if(/^get$/i.test(e.type))throw new Error('jquery.form: requestFormat "json" needs a method with a body, such as POST');for(var r={},n=Object.prototype.hasOwnProperty,a=0;a<t.length;a++){var o=t[a].name;n.call(r,o)?Array.isArray(r[o])?r[o].push(t[a].value):l(r,o,[r[o],t[a].value]):l(r,o,t[a].value)}var i=e.extraData;for(var u in i)n.call(i,u)&&l(r,u,i[u]);e.data=JSON.stringify(r),e.contentType="application/json; charset=UTF-8"}(t,y):function(e,t,r){if(r&&(t=t?t+"&"+r:r),"GET"===e.type.toUpperCase()){var n=e.url.indexOf("#"),a=n<0?e.url:e.url.slice(0,n);e.url=a+(a.indexOf("?")>=0?"&":"?")+t+e.url.slice(a.length),e.data=null}else e.data=t}(t,J(y,h),x),{form:f,$form:e,fields:y,controls:b,options:t,method:d,traditional:h}))},deliver:function(e){var t=e.$form,r=e.options,n=[];if(r.resetForm&&n.push(function(){t.resetForm()}),r.clearForm&&n.push(function(){t.clearForm(r.includeHidden)}),!r.dataType&&r.target){var a=d(r.success);n.push(function(e,t,n){var o=arguments,i=r.replaceTarget?"replaceWith":"html",u=A(r.target);"string"==typeof e?u[i](e):w("target: the response was parsed by jQuery, so it is not inserted"),u.length||p(a,this,o),u.each(function(){p(a,this,o)})})}else u.merge(n,d(r.success));if(r.success=function(e,a,o){for(var i=r.context||this,u=0,s=n.length;u<s;u++)n[u].apply(i,[e,a,o||t,t])},r.error){var o=d(r.error);r.error=function(e,n,a){p(o,r.context||this,[e,n,a,t])}}if(r.complete){var i=d(r.complete);r.complete=function(e,n){p(i,r.context||this,[e,n,t])}}},chooseTransport:function(e){var r=e.$form,n=e.options,a=u("input[type=file]:enabled",r).add(u(e.controls).filter("input[type=file]")).filter(function(){return""!==u(this).val()}).length>0,i=/^[\t\n\f\r ]*multipart\/form-data[\t\n\f\r ]*$/i,s=i.test(o.attribute(r[0],"enctype"))||i.test(o.attribute(r[0],"encoding")),c=t.fileapi&&t.formdata;w("fileAPI :"+c);var l=(a||s)&&!c,f=(a||s)&&c?"formdata":"ajax";if(!1!==n.iframe&&(n.iframe||l)&&(f="iframe"),"iframe"!==f||n.iframe||F("iframe","choosing the iframe transport automatically without FormData is deprecated, set iframe: true"),"ajax"!==f&&"json"===n.requestFormat)throw new Error('jquery.form: requestFormat "json" cannot send files or use the iframe transport');return f}}}!function(e){var t={};t.fileapi=void 0!==e('<input type="file">').get(0).files,t.formdata=void 0!==r.FormData;var n=!!e.fn.prop;var o={attribute:R,property:function(e,t){var r=n?e[t]:void 0;return"string"==typeof r?r:R(e,t)}},i=Z(t),u=be(t,o,i),s={iframe:ye(n,o),formdata:re,ajax:ne};e.fn.attr2=function(){if(F("attr2","attr2 is deprecated, use .prop() or .attr()"),!n)return this.attr.apply(this,arguments);var e=this.prop.apply(this,arguments);return e&&e.jquery||"string"==typeof e?e:this.attr.apply(this,arguments)},e.fn.ajaxSubmit=function(t,r,n,a){if(E(e.fn.jquery),!this.length)return w("ajaxSubmit: skipping submit process - no element selected"),this;if(!e.ajax)throw new Error("jquery.form: ajaxSubmit needs the full jQuery build; this jQuery has no $.ajax");var o=u.prepare(this,k(t,r,n,a));if(!o)return this;u.deliver(o);var i=s[u.chooseTransport(o)](o);this.removeData("jqxhr").data("jqxhr",i);for(var c=0;c<o.controls.length;c++)o.controls[c]=null;return this.trigger("form-submit-notify",[this,o.options]),this},e.fn.ajaxForm=X,e.fn.ajaxFormUnbind=H,e.fn.formToArray=function(e,t,r){var n=i.collect(this[0],e,r);return t&&t.push.apply(t,n.controls),n.fields},e.fn.formSerialize=function(e){return J(this.formToArray(e))},e.fn.fieldSerialize=function(t){var r=[];return Q(),this.each(function(){var n=this.name;if(n&&"form"!==d(this)){var a=e.fieldValue(this,t);if(a&&a.constructor===Array)for(var o=0,i=a.length;o<i;o++)r.push({name:n,value:a[o]});else null!=a&&r.push({name:this.name,value:a})}}),J(r)},e.fn.fieldValue=function(t){for(var r=[],n=0,a=this.length;n<a;n++){var o=this[n],i=e.fieldValue(o,t);null==i||i.constructor===Array&&!i.length||(i.constructor===Array?e.merge(r,i):r.push(i))}return r},e.fieldValue=B,e.fn.clearForm=function(t){return this.each(function(){e("input,select,textarea",this).clearFields(t)})},e.fn.clearInputs=function(e){return F("clearInputs","clearInputs is deprecated, use clearFields"),this.clearFields(e)},e.fn.clearFields=function(t){var r=/^(?:color|date|datetime|datetime-local|email|month|number|password|range|search|tel|text|time|url|week)$/i;return this.each(function(){var n=this.type,o=d(this);r.test(n)||"textarea"===o?this.value="":"checkbox"===n||"radio"===n?this.checked=!1:"select"===o?this.selectedIndex=-1:"file"===n?/MSIE/.test(a.userAgent)?e(this).replaceWith(e(this).clone(!0)):e(this).val(""):t&&(!0===t&&/hidden/.test(n)||"string"==typeof t&&e(this).is(t))&&(this.value="")})},e.fn.resetForm=function(){return this.each(function(){var t=e(this),r=d(this);switch(r){case"input":return this.checked=this.defaultChecked,"file"===this.type?this.value="":/^(?:checkbox|radio|hidden|submit|reset|button|image)$/.test(this.type)||(this.value=this.defaultValue),!0;case"textarea":return this.value=this.defaultValue,!0;case"option":case"optgroup":var n=t.parents("select");return n.length&&n[0].multiple?"option"===r?this.selected=this.defaultSelected:t.find("option").resetForm():n.resetForm(),!0;case"select":return t.find("option").each(function(){this.selected=this.defaultSelected}),!0;case"label":var a=this.htmlFor&&this.ownerDocument.getElementById(this.htmlFor);return t.find("input,select,textarea").add(a).filter("input,select,textarea").resetForm(),!0;case"form":return f(this,"reset"),!0;default:return t.find("form,input,label,select,textarea").resetForm(),!0}})},e.fn.enable=function(e){return void 0===e&&(e=!0),this.each(function(){this.disabled=!e})},e.fn.selected=function(t){return void 0===t&&(t=!0),this.each(function(){var r=this.type;if("checkbox"===r||"radio"===r)this.checked=t;else if("option"===d(this)){var n=e(this).parent("select");t&&n[0]&&"select-one"===n[0].type&&n.find("option").selected(!1),this.selected=t}})},e.fn.ajaxSubmit.debug=!1}(e)});
/*! jquery-qrcode v0.18.0 - https://larsjung.de/jquery-qrcode/ */
!function(t,r){"object"==typeof exports&&"object"==typeof module?module.exports=r():"function"==typeof define&&define.amd?define("jquery-qrcode",[],r):"object"==typeof exports?exports["jquery-qrcode"]=r():t["jquery-qrcode"]=r()}("undefined"!=typeof self?self:this,function(){return n={},o.m=e=[function(t,r,f){function p(t){return t&&"string"==typeof t.tagName&&"IMG"===t.tagName.toUpperCase()}function h(t,r,e,n,o){e=Math.max(1,e||1),n=Math.min(40,n||40);for(var i=e;i<=n;i+=1)try{return function(t,r,e,n){var o={},i=f(1);i.stringToBytes=i.stringToBytesFuncs["UTF-8"];var a=i(e,r);a.addData(t),a.make(),n=n||0;var u=a.getModuleCount(),s=u+2*n;return o.text=t,o.level=r,o.version=e,o.module_count=s,o.is_dark=function(t,r){return r-=n,0<=(t-=n)&&t<u&&0<=r&&r<u&&a.isDark(t,r)},o.add_blank=function(a,u,f,l){var c=o.is_dark,g=1/s;o.is_dark=function(t,r){var e=r*g,n=t*g,o=e+g,i=n+g;return c(t,r)&&(o<a||f<e||i<u||l<n)}},o}(t,r,i,o)}catch(t){}}function i(t,r,e){p(e.background)?r.drawImage(e.background,0,0,e.size,e.size):e.background&&(r.fillStyle=e.background,r.fillRect(e.left,e.top,e.size,e.size));var n,o,i,a,u,f,l,c,g,s,h,d,v=e.mode;1===v||2===v?function(t,r,e){var n=e.size,o="bold "+e.mSize*n+"px "+e.fontname,i=w("<canvas/>")[0].getContext("2d");i.font=o;var a=i.measureText(e.label).width,u=e.mSize,f=a/n,l=(1-f)*e.mPosX,c=(1-u)*e.mPosY,g=l+f,s=c+u;1===e.mode?t.add_blank(0,c-.01,n,s+.01):t.add_blank(l-.01,c-.01,.01+g,s+.01),r.fillStyle=e.fontcolor,r.font=o,r.fillText(e.label,l*n,c*n+.75*e.mSize*n)}(t,r,e):!p(e.image)||3!==v&&4!==v||(n=t,o=r,a=(i=e).size,u=i.image.naturalWidth||1,f=i.image.naturalHeight||1,l=i.mSize,g=(1-(c=l*u/f))*i.mPosX,s=(1-l)*i.mPosY,h=g+c,d=s+l,3===i.mode?n.add_blank(0,s-.01,a,d+.01):n.add_blank(g-.01,s-.01,.01+h,d+.01),o.drawImage(i.image,g*a,s*a,c*a,l*a))}function s(t,r,e,n,o,i,a,u){t.is_dark(a,u)&&r.r(n,o,i,i)}function d(t,r,e,n,o,i,a,u){var f,l,c,g,s,h,d,v,p,w,y,m,b,k,x,B,C,A,M,S=n+i,L=o+i,D=e.radius*i,T=a-1,z=a+1,P=u-1,j=u+1,I=t.is_dark,_=I(a,u),q=I(T,P),O=I(T,u),F=I(T,j),R=I(a,j),H=I(z,j),N=I(z,u),U=I(z,P),V=I(a,P);_?(w=r,y=n,m=o,b=S,k=L,x=D,C=!O&&!R,A=!N&&!R,M=!N&&!V,(B=!O&&!V)?w.m(y+x,m):w.m(y,m),C?w.l(b-x,m).a(b,m,b,k,x):w.l(b,m),A?w.l(b,k-x).a(b,k,y,k,x):w.l(b,k),M?w.l(y+x,k).a(y,k,y,m,x):w.l(y,k),B?w.l(y,m+x).a(y,m,b,m,x):w.l(y,m)):(f=r,l=n,c=o,g=S,s=L,h=D,d=O&&R&&F,v=N&&R&&H,p=N&&V&&U,O&&V&&q&&f.m(l+h,c).l(l,c).l(l,c+h).a(l,c,l+h,c,h),d&&f.m(g-h,c).l(g,c).l(g,c+h).a(g,c,g-h,c,h),v&&f.m(g-h,s).l(g,s).l(g,s-h).a(g,s,g-h,s,h),p&&f.m(l+h,s).l(l,s).l(l,s-h).a(l,s,l+h,s,h))}function n(t,r){var e=h(r.text,r.ecLevel,r.minVersion,r.maxVersion,r.quiet);if(!e)return null;var n=w(t).data("qrcode",e),o=n[0].getContext("2d");return i(e,o,r),function(t,e,r){var n=t.module_count,o=r.size/n,i=s;0<r.radius&&r.radius<=.5&&(i=d);var a={m:function(t,r){return e.moveTo(t,r),a},l:function(t,r){return e.lineTo(t,r),a},a:function(){return e.arcTo.apply(e,arguments),a},r:function(){return e.rect.apply(e,arguments),a}};e.beginPath();for(var u,f=0;f<n;f+=1)for(var l=0;l<n;l+=1){var c=r.left+l*o,g=r.top+f*o;i(t,a,r,c,g,o,f,l)}p(r.fill)?(e.strokeStyle="rgba(0,0,0,0.5)",e.lineWidth=2,e.stroke(),u=e.globalCompositeOperation,e.globalCompositeOperation="destination-out",e.fill(),e.globalCompositeOperation=u,e.clip(),e.drawImage(r.fill,0,0,r.size,r.size),e.restore()):(e.fillStyle=r.fill,e.fill())}(e,o,r),n}function e(t){var r=w("<canvas/>").attr("width",t.size).attr("height",t.size);return n(r,t)}function o(t){return"canvas"===t.render?e(t):"image"===t.render?(r=t,w("<img/>").attr("src",e(r)[0].toDataURL("image/png"))):function(t){var r=h(t.text,t.ecLevel,t.minVersion,t.maxVersion,t.quiet);if(!r)return null;var e=t.size,n=t.background,o=Math.floor,i=r.module_count,a=o(e/i),u=o(.5*(e-a*i)),f={position:"relative",left:0,top:0,padding:0,margin:0,width:e,height:e},l={position:"absolute",padding:0,margin:0,width:a,height:a,"background-color":t.fill},c=w("<div/>").data("qrcode",r).css(f);n&&c.css("background-color",n);for(var g=0;g<i;g+=1)for(var s=0;s<i;s+=1)r.is_dark(g,s)&&w("<div/>").css(l).css({left:u+s*a,top:u+g*a}).appendTo(c);return c}(t);var r}var w=window.jQuery,a={render:"canvas",minVersion:1,maxVersion:40,ecLevel:"L",left:0,top:0,size:200,fill:"#000",background:"#fff",text:"no text",radius:0,quiet:0,mode:0,mSize:.1,mPosX:.5,mPosY:.5,label:"no label",fontname:"sans",fontcolor:"#000",image:null};w.fn.qrcode=t.exports=function(t){var e=w.extend({},a,t);return this.each(function(t,r){"canvas"===r.nodeName.toLowerCase()?n(r,e):w(r).append(o(e))})}},function(t,r,e){var n,o,i,a=function(){function i(t,r){function a(t,r){c=function(t){for(var r=new Array(t),e=0;e<t;e+=1){r[e]=new Array(t);for(var n=0;n<t;n+=1)r[e][n]=null}return r}(g=4*u+17),e(0,0),e(g-7,0),e(0,g-7),i(),o(),d(t,r),7<=u&&s(t),null==n&&(n=p(u,f,l)),v(n,r)}var u=t,f=y[r],c=null,g=0,n=null,l=[],h={},e=function(t,r){for(var e=-1;e<=7;e+=1)if(!(t+e<=-1||g<=t+e))for(var n=-1;n<=7;n+=1)r+n<=-1||g<=r+n||(c[t+e][r+n]=0<=e&&e<=6&&(0==n||6==n)||0<=n&&n<=6&&(0==e||6==e)||2<=e&&e<=4&&2<=n&&n<=4)},o=function(){for(var t=8;t<g-8;t+=1)null==c[t][6]&&(c[t][6]=t%2==0);for(var r=8;r<g-8;r+=1)null==c[6][r]&&(c[6][r]=r%2==0)},i=function(){for(var t=m.getPatternPosition(u),r=0;r<t.length;r+=1)for(var e=0;e<t.length;e+=1){var n=t[r],o=t[e];if(null==c[n][o])for(var i=-2;i<=2;i+=1)for(var a=-2;a<=2;a+=1)c[n+i][o+a]=-2==i||2==i||-2==a||2==a||0==i&&0==a}},s=function(t){for(var r=m.getBCHTypeNumber(u),e=0;e<18;e+=1){var n=!t&&1==(r>>e&1);c[Math.floor(e/3)][e%3+g-8-3]=n}for(e=0;e<18;e+=1){n=!t&&1==(r>>e&1);c[e%3+g-8-3][Math.floor(e/3)]=n}},d=function(t,r){for(var e=f<<3|r,n=m.getBCHTypeInfo(e),o=0;o<15;o+=1){var i=!t&&1==(n>>o&1);o<6?c[o][8]=i:o<8?c[o+1][8]=i:c[g-15+o][8]=i}for(o=0;o<15;o+=1){i=!t&&1==(n>>o&1);o<8?c[8][g-o-1]=i:o<9?c[8][15-o-1+1]=i:c[8][15-o-1]=i}c[g-8][8]=!t},v=function(t,r){for(var e=-1,n=g-1,o=7,i=0,a=m.getMaskFunction(r),u=g-1;0<u;u-=2)for(6==u&&--u;;){for(var f,l=0;l<2;l+=1){null==c[n][u-l]&&(f=!1,i<t.length&&(f=1==(t[i]>>>o&1)),a(n,u-l)&&(f=!f),c[n][u-l]=f,-1==--o&&(i+=1,o=7))}if((n+=e)<0||g<=n){n-=e,e=-e;break}}},p=function(t,r,e){for(var n=A.getRSBlocks(t,r),o=M(),i=0;i<e.length;i+=1){var a=e[i];o.put(a.getMode(),4),o.put(a.getLength(),m.getLengthInBits(a.getMode(),t)),a.write(o)}for(var u=0,i=0;i<n.length;i+=1)u+=n[i].dataCount;if(o.getLengthInBits()>8*u)throw"code length overflow. ("+o.getLengthInBits()+">"+8*u+")";for(o.getLengthInBits()+4<=8*u&&o.put(0,4);o.getLengthInBits()%8!=0;)o.putBit(!1);for(;!(o.getLengthInBits()>=8*u||(o.put(236,8),o.getLengthInBits()>=8*u));)o.put(17,8);return function(t,r){for(var e=0,n=0,o=0,i=new Array(r.length),a=new Array(r.length),u=0;u<r.length;u+=1){var f=r[u].dataCount,l=r[u].totalCount-f,n=Math.max(n,f),o=Math.max(o,l);i[u]=new Array(f);for(var c=0;c<i[u].length;c+=1)i[u][c]=255&t.getBuffer()[c+e];e+=f;var g=m.getErrorCorrectPolynomial(l),s=b(i[u],g.getLength()-1).mod(g);a[u]=new Array(g.getLength()-1);for(c=0;c<a[u].length;c+=1){var h=c+s.getLength()-a[u].length;a[u][c]=0<=h?s.getAt(h):0}}for(var d=0,c=0;c<r.length;c+=1)d+=r[c].totalCount;for(var v=new Array(d),p=0,c=0;c<n;c+=1)for(u=0;u<r.length;u+=1)c<i[u].length&&(v[p]=i[u][c],p+=1);for(c=0;c<o;c+=1)for(u=0;u<r.length;u+=1)c<a[u].length&&(v[p]=a[u][c],p+=1);return v}(o,n)};h.addData=function(t,r){var e=null;switch(r=r||"Byte"){case"Numeric":e=S(t);break;case"Alphanumeric":e=L(t);break;case"Byte":e=D(t);break;case"Kanji":e=T(t);break;default:throw"mode:"+r}l.push(e),n=null},h.isDark=function(t,r){if(t<0||g<=t||r<0||g<=r)throw t+","+r;return c[t][r]},h.getModuleCount=function(){return g},h.make=function(){if(u<1){for(var t=1;t<40;t++){for(var r=A.getRSBlocks(t,f),e=M(),n=0;n<l.length;n++){var o=l[n];e.put(o.getMode(),4),e.put(o.getLength(),m.getLengthInBits(o.getMode(),t)),o.write(e)}for(var i=0,n=0;n<r.length;n++)i+=r[n].dataCount;if(e.getLengthInBits()<=8*i)break}u=t}a(!1,function(){for(var t=0,r=0,e=0;e<8;e+=1){a(!0,e);var n=m.getLostPoint(h);(0==e||n<t)&&(t=n,r=e)}return r}())},h.createTableTag=function(t,r){t=t||2;var e="";e+='<table style="',e+=" border-width: 0px; border-style: none;",e+=" border-collapse: collapse;",e+=" padding: 0px; margin: "+(r=void 0===r?4*t:r)+"px;",e+='">',e+="<tbody>";for(var n=0;n<h.getModuleCount();n+=1){e+="<tr>";for(var o=0;o<h.getModuleCount();o+=1)e+='<td style="',e+=" border-width: 0px; border-style: none;",e+=" border-collapse: collapse;",e+=" padding: 0px; margin: 0px;",e+=" width: "+t+"px;",e+=" height: "+t+"px;",e+=" background-color: ",e+=h.isDark(n,o)?"#000000":"#ffffff",e+=";",e+='"/>';e+="</tr>"}return e+="</tbody>",e+="</table>"},h.createSvgTag=function(t,r,e,n){var o={};"object"==typeof arguments[0]&&(t=(o=arguments[0]).cellSize,r=o.margin,e=o.alt,n=o.title),t=t||2,r=void 0===r?4*t:r,(e="string"==typeof e?{text:e}:e||{}).text=e.text||null,e.id=e.text?e.id||"qrcode-description":null,(n="string"==typeof n?{text:n}:n||{}).text=n.text||null,n.id=n.text?n.id||"qrcode-title":null;var i,a,u,f=h.getModuleCount()*t+2*r,l="",c="l"+t+",0 0,"+t+" -"+t+",0 0,-"+t+"z ";for(l+='<svg version="1.1" xmlns="http://www.w3.org/2000/svg"',l+=o.scalable?"":' width="'+f+'px" height="'+f+'px"',l+=' viewBox="0 0 '+f+" "+f+'" ',l+=' preserveAspectRatio="xMinYMin meet"',l+=n.text||e.text?' role="img" aria-labelledby="'+w([n.id,e.id].join(" ").trim())+'"':"",l+=">",l+=n.text?'<title id="'+w(n.id)+'">'+w(n.text)+"</title>":"",l+=e.text?'<description id="'+w(e.id)+'">'+w(e.text)+"</description>":"",l+='<rect width="100%" height="100%" fill="white" cx="0" cy="0"/>',l+='<path d="',a=0;a<h.getModuleCount();a+=1)for(u=a*t+r,i=0;i<h.getModuleCount();i+=1)h.isDark(a,i)&&(l+="M"+(i*t+r)+","+u+c);return l+='" stroke="transparent" fill="black"/>',l+="</svg>"},h.createDataURL=function(o,t){o=o||2,t=void 0===t?4*o:t;var r=h.getModuleCount()*o+2*t,i=t,a=r-t;return P(r,r,function(t,r){if(i<=t&&t<a&&i<=r&&r<a){var e=Math.floor((t-i)/o),n=Math.floor((r-i)/o);return h.isDark(n,e)?0:1}return 1})},h.createImgTag=function(t,r,e){t=t||2,r=void 0===r?4*t:r;var n=h.getModuleCount()*t+2*r,o="";return o+="<img",o+=' src="',o+=h.createDataURL(t,r),o+='"',o+=' width="',o+=n,o+='"',o+=' height="',o+=n,o+='"',e&&(o+=' alt="',o+=w(e),o+='"'),o+="/>"};var w=function(t){for(var r="",e=0;e<t.length;e+=1){var n=t.charAt(e);switch(n){case"<":r+="&lt;";break;case">":r+="&gt;";break;case"&":r+="&amp;";break;case'"':r+="&quot;";break;default:r+=n}}return r};return h.createASCII=function(t,r){if((t=t||1)<2)return function(t){t=void 0===t?2:t;for(var r,e,n,o,i=+h.getModuleCount()+2*t,a=t,u=i-t,f={"██":"█","█ ":"▀"," █":"▄","  ":" "},l={"██":"▀","█ ":"▀"," █":" ","  ":" "},c="",g=0;g<i;g+=2){for(e=Math.floor(g-a),n=Math.floor(g+1-a),r=0;r<i;r+=1)o="█",a<=r&&r<u&&a<=g&&g<u&&h.isDark(e,Math.floor(r-a))&&(o=" "),a<=r&&r<u&&a<=g+1&&g+1<u&&h.isDark(n,Math.floor(r-a))?o+=" ":o+="█",c+=t<1&&u<=g+1?l[o]:f[o];c+="\n"}return i%2&&0<t?c.substring(0,c.length-i-1)+Array(1+i).join("▀"):c.substring(0,c.length-1)}(r);--t,r=void 0===r?2*t:r;for(var e,n,o,i=h.getModuleCount()*t+2*r,a=r,u=i-r,f=Array(t+1).join("██"),l=Array(t+1).join("  "),c="",g="",s=0;s<i;s+=1){for(n=Math.floor((s-a)/t),g="",e=0;e<i;e+=1)o=1,a<=e&&e<u&&a<=s&&s<u&&h.isDark(n,Math.floor((e-a)/t))&&(o=0),g+=o?f:l;for(n=0;n<t;n+=1)c+=g+"\n"}return c.substring(0,c.length-1)},h.renderTo2dContext=function(t,r){r=r||2;for(var e=h.getModuleCount(),n=0;n<e;n++)for(var o=0;o<e;o++)t.fillStyle=h.isDark(n,o)?"black":"white",t.fillRect(n*r,o*r,r,r)},h}i.stringToBytes=(i.stringToBytesFuncs={default:function(t){for(var r=[],e=0;e<t.length;e+=1){var n=t.charCodeAt(e);r.push(255&n)}return r}}).default,i.createStringToBytes=function(u,f){var i=function(){function t(){var t=r.read();if(-1==t)throw"eof";return t}for(var r=z(u),e=0,n={};;){var o=r.read();if(-1==o)break;var i=t(),a=t()<<8|t();n[String.fromCharCode(o<<8|i)]=a,e+=1}if(e!=f)throw e+" != "+f;return n}(),a="?".charCodeAt(0);return function(t){for(var r=[],e=0;e<t.length;e+=1){var n,o=t.charCodeAt(e);o<128?r.push(o):"number"==typeof(n=i[t.charAt(e)])?(255&n)==n?r.push(n):(r.push(n>>>8),r.push(255&n)):r.push(a)}return r}};var r,t,a=1,u=2,o=4,f=8,y={L:1,M:0,Q:3,H:2},e=0,n=1,l=2,c=3,g=4,s=5,h=6,d=7,m=(r=[[],[6,18],[6,22],[6,26],[6,30],[6,34],[6,22,38],[6,24,42],[6,26,46],[6,28,50],[6,30,54],[6,32,58],[6,34,62],[6,26,46,66],[6,26,48,70],[6,26,50,74],[6,30,54,78],[6,30,56,82],[6,30,58,86],[6,34,62,90],[6,28,50,72,94],[6,26,50,74,98],[6,30,54,78,102],[6,28,54,80,106],[6,32,58,84,110],[6,30,58,86,114],[6,34,62,90,118],[6,26,50,74,98,122],[6,30,54,78,102,126],[6,26,52,78,104,130],[6,30,56,82,108,134],[6,34,60,86,112,138],[6,30,58,86,114,142],[6,34,62,90,118,146],[6,30,54,78,102,126,150],[6,24,50,76,102,128,154],[6,28,54,80,106,132,158],[6,32,58,84,110,136,162],[6,26,54,82,110,138,166],[6,30,58,86,114,142,170]],(t={}).getBCHTypeInfo=function(t){for(var r=t<<10;0<=v(r)-v(1335);)r^=1335<<v(r)-v(1335);return 21522^(t<<10|r)},t.getBCHTypeNumber=function(t){for(var r=t<<12;0<=v(r)-v(7973);)r^=7973<<v(r)-v(7973);return t<<12|r},t.getPatternPosition=function(t){return r[t-1]},t.getMaskFunction=function(t){switch(t){case e:return function(t,r){return(t+r)%2==0};case n:return function(t,r){return t%2==0};case l:return function(t,r){return r%3==0};case c:return function(t,r){return(t+r)%3==0};case g:return function(t,r){return(Math.floor(t/2)+Math.floor(r/3))%2==0};case s:return function(t,r){return t*r%2+t*r%3==0};case h:return function(t,r){return(t*r%2+t*r%3)%2==0};case d:return function(t,r){return(t*r%3+(t+r)%2)%2==0};default:throw"bad maskPattern:"+t}},t.getErrorCorrectPolynomial=function(t){for(var r=b([1],0),e=0;e<t;e+=1)r=r.multiply(b([1,p.gexp(e)],0));return r},t.getLengthInBits=function(t,r){if(1<=r&&r<10)switch(t){case a:return 10;case u:return 9;case o:case f:return 8;default:throw"mode:"+t}else if(r<27)switch(t){case a:return 12;case u:return 11;case o:return 16;case f:return 10;default:throw"mode:"+t}else{if(!(r<41))throw"type:"+r;switch(t){case a:return 14;case u:return 13;case o:return 16;case f:return 12;default:throw"mode:"+t}}},t.getLostPoint=function(t){for(var r=t.getModuleCount(),e=0,n=0;n<r;n+=1)for(var o=0;o<r;o+=1){for(var i=0,a=t.isDark(n,o),u=-1;u<=1;u+=1)if(!(n+u<0||r<=n+u))for(var f=-1;f<=1;f+=1)o+f<0||r<=o+f||0==u&&0==f||a==t.isDark(n+u,o+f)&&(i+=1);5<i&&(e+=3+i-5)}for(n=0;n<r-1;n+=1)for(o=0;o<r-1;o+=1){var l=0;t.isDark(n,o)&&(l+=1),t.isDark(n+1,o)&&(l+=1),t.isDark(n,o+1)&&(l+=1),t.isDark(n+1,o+1)&&(l+=1),0!=l&&4!=l||(e+=3)}for(n=0;n<r;n+=1)for(o=0;o<r-6;o+=1)t.isDark(n,o)&&!t.isDark(n,o+1)&&t.isDark(n,o+2)&&t.isDark(n,o+3)&&t.isDark(n,o+4)&&!t.isDark(n,o+5)&&t.isDark(n,o+6)&&(e+=40);for(o=0;o<r;o+=1)for(n=0;n<r-6;n+=1)t.isDark(n,o)&&!t.isDark(n+1,o)&&t.isDark(n+2,o)&&t.isDark(n+3,o)&&t.isDark(n+4,o)&&!t.isDark(n+5,o)&&t.isDark(n+6,o)&&(e+=40);for(var c=0,o=0;o<r;o+=1)for(n=0;n<r;n+=1)t.isDark(n,o)&&(c+=1);return e+=Math.abs(100*c/r/r-50)/5*10},t);function v(t){for(var r=0;0!=t;)r+=1,t>>>=1;return r}var p=function(){for(var r=new Array(256),e=new Array(256),t=0;t<8;t+=1)r[t]=1<<t;for(t=8;t<256;t+=1)r[t]=r[t-4]^r[t-5]^r[t-6]^r[t-8];for(t=0;t<255;t+=1)e[r[t]]=t;var n={glog:function(t){if(t<1)throw"glog("+t+")";return e[t]},gexp:function(t){for(;t<0;)t+=255;for(;256<=t;)t-=255;return r[t]}};return n}();function b(n,o){if(void 0===n.length)throw n.length+"/"+o;var r=function(){for(var t=0;t<n.length&&0==n[t];)t+=1;for(var r=new Array(n.length-t+o),e=0;e<n.length-t;e+=1)r[e]=n[e+t];return r}(),i={getAt:function(t){return r[t]},getLength:function(){return r.length},multiply:function(t){for(var r=new Array(i.getLength()+t.getLength()-1),e=0;e<i.getLength();e+=1)for(var n=0;n<t.getLength();n+=1)r[e+n]^=p.gexp(p.glog(i.getAt(e))+p.glog(t.getAt(n)));return b(r,0)},mod:function(t){if(i.getLength()-t.getLength()<0)return i;for(var r=p.glog(i.getAt(0))-p.glog(t.getAt(0)),e=new Array(i.getLength()),n=0;n<i.getLength();n+=1)e[n]=i.getAt(n);for(n=0;n<t.getLength();n+=1)e[n]^=p.gexp(p.glog(t.getAt(n))+r);return b(e,0).mod(t)}};return i}function w(){var e=[],o={writeByte:function(t){e.push(255&t)},writeShort:function(t){o.writeByte(t),o.writeByte(t>>>8)},writeBytes:function(t,r,e){r=r||0,e=e||t.length;for(var n=0;n<e;n+=1)o.writeByte(t[n+r])},writeString:function(t){for(var r=0;r<t.length;r+=1)o.writeByte(t.charCodeAt(r))},toByteArray:function(){return e},toString:function(){var t="";t+="[";for(var r=0;r<e.length;r+=1)0<r&&(t+=","),t+=e[r];return t+="]"}};return o}function k(){function e(t){a+=String.fromCharCode(r(63&t))}var n=0,o=0,i=0,a="",t={},r=function(t){if(!(t<0)){if(t<26)return 65+t;if(t<52)return t-26+97;if(t<62)return t-52+48;if(62==t)return 43;if(63==t)return 47}throw"n:"+t};return t.writeByte=function(t){for(n=n<<8|255&t,o+=8,i+=1;6<=o;)e(n>>>o-6),o-=6},t.flush=function(){if(0<o&&(e(n<<6-o),o=n=0),i%3!=0)for(var t=3-i%3,r=0;r<t;r+=1)a+="="},t.toString=function(){return a},t}function x(t,r){var n=t,o=r,d=new Array(t*r),e={setPixel:function(t,r,e){d[r*n+t]=e},write:function(t){t.writeString("GIF87a"),t.writeShort(n),t.writeShort(o),t.writeByte(128),t.writeByte(0),t.writeByte(0),t.writeByte(0),t.writeByte(0),t.writeByte(0),t.writeByte(255),t.writeByte(255),t.writeByte(255),t.writeString(","),t.writeShort(0),t.writeShort(0),t.writeShort(n),t.writeShort(o),t.writeByte(0);var r=i(2);t.writeByte(2);for(var e=0;255<r.length-e;)t.writeByte(255),t.writeBytes(r,e,255),e+=255;t.writeByte(r.length-e),t.writeBytes(r,e,r.length-e),t.writeByte(0),t.writeString(";")}},i=function(t){for(var r=1<<t,e=1+(1<<t),n=t+1,o=v(),i=0;i<r;i+=1)o.add(String.fromCharCode(i));o.add(String.fromCharCode(r)),o.add(String.fromCharCode(e));var a,u,f,l=w(),c=(a=l,f=u=0,{write:function(t,r){if(t>>>r!=0)throw"length over";for(;8<=u+r;)a.writeByte(255&(t<<u|f)),r-=8-u,t>>>=8-u,u=f=0;f|=t<<u,u+=r},flush:function(){0<u&&a.writeByte(f)}});c.write(r,n);var g=0,s=String.fromCharCode(d[g]);for(g+=1;g<d.length;){var h=String.fromCharCode(d[g]);g+=1,o.contains(s+h)?s+=h:(c.write(o.indexOf(s),n),o.size()<4095&&(o.size()==1<<n&&(n+=1),o.add(s+h)),s=h)}return c.write(o.indexOf(s),n),c.write(e,n),c.flush(),l.toByteArray()},v=function(){var r={},e=0,n={add:function(t){if(n.contains(t))throw"dup key:"+t;r[t]=e,e+=1},size:function(){return e},indexOf:function(t){return r[t]},contains:function(t){return void 0!==r[t]}};return n};return e}var B,C,A=(B=[[1,26,19],[1,26,16],[1,26,13],[1,26,9],[1,44,34],[1,44,28],[1,44,22],[1,44,16],[1,70,55],[1,70,44],[2,35,17],[2,35,13],[1,100,80],[2,50,32],[2,50,24],[4,25,9],[1,134,108],[2,67,43],[2,33,15,2,34,16],[2,33,11,2,34,12],[2,86,68],[4,43,27],[4,43,19],[4,43,15],[2,98,78],[4,49,31],[2,32,14,4,33,15],[4,39,13,1,40,14],[2,121,97],[2,60,38,2,61,39],[4,40,18,2,41,19],[4,40,14,2,41,15],[2,146,116],[3,58,36,2,59,37],[4,36,16,4,37,17],[4,36,12,4,37,13],[2,86,68,2,87,69],[4,69,43,1,70,44],[6,43,19,2,44,20],[6,43,15,2,44,16],[4,101,81],[1,80,50,4,81,51],[4,50,22,4,51,23],[3,36,12,8,37,13],[2,116,92,2,117,93],[6,58,36,2,59,37],[4,46,20,6,47,21],[7,42,14,4,43,15],[4,133,107],[8,59,37,1,60,38],[8,44,20,4,45,21],[12,33,11,4,34,12],[3,145,115,1,146,116],[4,64,40,5,65,41],[11,36,16,5,37,17],[11,36,12,5,37,13],[5,109,87,1,110,88],[5,65,41,5,66,42],[5,54,24,7,55,25],[11,36,12,7,37,13],[5,122,98,1,123,99],[7,73,45,3,74,46],[15,43,19,2,44,20],[3,45,15,13,46,16],[1,135,107,5,136,108],[10,74,46,1,75,47],[1,50,22,15,51,23],[2,42,14,17,43,15],[5,150,120,1,151,121],[9,69,43,4,70,44],[17,50,22,1,51,23],[2,42,14,19,43,15],[3,141,113,4,142,114],[3,70,44,11,71,45],[17,47,21,4,48,22],[9,39,13,16,40,14],[3,135,107,5,136,108],[3,67,41,13,68,42],[15,54,24,5,55,25],[15,43,15,10,44,16],[4,144,116,4,145,117],[17,68,42],[17,50,22,6,51,23],[19,46,16,6,47,17],[2,139,111,7,140,112],[17,74,46],[7,54,24,16,55,25],[34,37,13],[4,151,121,5,152,122],[4,75,47,14,76,48],[11,54,24,14,55,25],[16,45,15,14,46,16],[6,147,117,4,148,118],[6,73,45,14,74,46],[11,54,24,16,55,25],[30,46,16,2,47,17],[8,132,106,4,133,107],[8,75,47,13,76,48],[7,54,24,22,55,25],[22,45,15,13,46,16],[10,142,114,2,143,115],[19,74,46,4,75,47],[28,50,22,6,51,23],[33,46,16,4,47,17],[8,152,122,4,153,123],[22,73,45,3,74,46],[8,53,23,26,54,24],[12,45,15,28,46,16],[3,147,117,10,148,118],[3,73,45,23,74,46],[4,54,24,31,55,25],[11,45,15,31,46,16],[7,146,116,7,147,117],[21,73,45,7,74,46],[1,53,23,37,54,24],[19,45,15,26,46,16],[5,145,115,10,146,116],[19,75,47,10,76,48],[15,54,24,25,55,25],[23,45,15,25,46,16],[13,145,115,3,146,116],[2,74,46,29,75,47],[42,54,24,1,55,25],[23,45,15,28,46,16],[17,145,115],[10,74,46,23,75,47],[10,54,24,35,55,25],[19,45,15,35,46,16],[17,145,115,1,146,116],[14,74,46,21,75,47],[29,54,24,19,55,25],[11,45,15,46,46,16],[13,145,115,6,146,116],[14,74,46,23,75,47],[44,54,24,7,55,25],[59,46,16,1,47,17],[12,151,121,7,152,122],[12,75,47,26,76,48],[39,54,24,14,55,25],[22,45,15,41,46,16],[6,151,121,14,152,122],[6,75,47,34,76,48],[46,54,24,10,55,25],[2,45,15,64,46,16],[17,152,122,4,153,123],[29,74,46,14,75,47],[49,54,24,10,55,25],[24,45,15,46,46,16],[4,152,122,18,153,123],[13,74,46,32,75,47],[48,54,24,14,55,25],[42,45,15,32,46,16],[20,147,117,4,148,118],[40,75,47,7,76,48],[43,54,24,22,55,25],[10,45,15,67,46,16],[19,148,118,6,149,119],[18,75,47,31,76,48],[34,54,24,34,55,25],[20,45,15,61,46,16]],(C={}).getRSBlocks=function(t,r){var e=function(t,r){switch(r){case y.L:return B[4*(t-1)+0];case y.M:return B[4*(t-1)+1];case y.Q:return B[4*(t-1)+2];case y.H:return B[4*(t-1)+3];default:return}}(t,r);if(void 0===e)throw"bad rs block @ typeNumber:"+t+"/errorCorrectionLevel:"+r;for(var n,o,i=e.length/3,a=[],u=0;u<i;u+=1)for(var f=e[3*u+0],l=e[3*u+1],c=e[3*u+2],g=0;g<f;g+=1)a.push((n=c,o=void 0,(o={}).totalCount=l,o.dataCount=n,o));return a},C),M=function(){var e=[],n=0,o={getBuffer:function(){return e},getAt:function(t){var r=Math.floor(t/8);return 1==(e[r]>>>7-t%8&1)},put:function(t,r){for(var e=0;e<r;e+=1)o.putBit(1==(t>>>r-e-1&1))},getLengthInBits:function(){return n},putBit:function(t){var r=Math.floor(n/8);e.length<=r&&e.push(0),t&&(e[r]|=128>>>n%8),n+=1}};return o},S=function(t){var r=a,n=t,e={getMode:function(){return r},getLength:function(t){return n.length},write:function(t){for(var r=n,e=0;e+2<r.length;)t.put(o(r.substring(e,e+3)),10),e+=3;e<r.length&&(r.length-e==1?t.put(o(r.substring(e,e+1)),4):r.length-e==2&&t.put(o(r.substring(e,e+2)),7))}},o=function(t){for(var r=0,e=0;e<t.length;e+=1)r=10*r+i(t.charAt(e));return r},i=function(t){if("0"<=t&&t<="9")return t.charCodeAt(0)-"0".charCodeAt(0);throw"illegal char :"+t};return e},L=function(t){var r=u,n=t,e={getMode:function(){return r},getLength:function(t){return n.length},write:function(t){for(var r=n,e=0;e+1<r.length;)t.put(45*o(r.charAt(e))+o(r.charAt(e+1)),11),e+=2;e<r.length&&t.put(o(r.charAt(e)),6)}},o=function(t){if("0"<=t&&t<="9")return t.charCodeAt(0)-"0".charCodeAt(0);if("A"<=t&&t<="Z")return t.charCodeAt(0)-"A".charCodeAt(0)+10;switch(t){case" ":return 36;case"$":return 37;case"%":return 38;case"*":return 39;case"+":return 40;case"-":return 41;case".":return 42;case"/":return 43;case":":return 44;default:throw"illegal char :"+t}};return e},D=function(t){var r=o,e=i.stringToBytes(t),n={getMode:function(){return r},getLength:function(t){return e.length},write:function(t){for(var r=0;r<e.length;r+=1)t.put(e[r],8)}};return n},T=function(t){var r=f,e=i.stringToBytesFuncs.SJIS;if(!e)throw"sjis not supported.";!function(){var t=e("友");if(2!=t.length||38726!=(t[0]<<8|t[1]))throw"sjis not supported."}();var o=e(t),n={getMode:function(){return r},getLength:function(t){return~~(o.length/2)},write:function(t){for(var r=o,e=0;e+1<r.length;){var n=(255&r[e])<<8|255&r[e+1];if(33088<=n&&n<=40956)n-=33088;else{if(!(57408<=n&&n<=60351))throw"illegal char at "+(e+1)+"/"+n;n-=49472}n=192*(n>>>8&255)+(255&n),t.put(n,13),e+=2}if(e<r.length)throw"illegal char at "+(e+1)}};return n},z=function(t){var e=t,n=0,o=0,i=0,r={read:function(){for(;i<8;){if(n>=e.length){if(0==i)return-1;throw"unexpected end of file./"+i}var t=e.charAt(n);if(n+=1,"="==t)return i=0,-1;t.match(/^\s$/)||(o=o<<6|a(t.charCodeAt(0)),i+=6)}var r=o>>>i-8&255;return i-=8,r}},a=function(t){if(65<=t&&t<=90)return t-65;if(97<=t&&t<=122)return t-97+26;if(48<=t&&t<=57)return t-48+52;if(43==t)return 62;if(47==t)return 63;throw"c:"+t};return r},P=function(t,r,e){for(var n=x(t,r),o=0;o<r;o+=1)for(var i=0;i<t;i+=1)n.setPixel(i,o,e(i,o));var a=w();n.write(a);for(var u=k(),f=a.toByteArray(),l=0;l<f.length;l+=1)u.writeByte(f[l]);return u.flush(),"data:image/gif;base64,"+u};return i}();a.stringToBytesFuncs["UTF-8"]=function(t){return function(t){for(var r=[],e=0;e<t.length;e++){var n=t.charCodeAt(e);n<128?r.push(n):n<2048?r.push(192|n>>6,128|63&n):n<55296||57344<=n?r.push(224|n>>12,128|n>>6&63,128|63&n):(e++,n=65536+((1023&n)<<10|1023&t.charCodeAt(e)),r.push(240|n>>18,128|n>>12&63,128|n>>6&63,128|63&n))}return r}(t)},o=[],void 0===(i="function"==typeof(n=function(){return a})?n.apply(r,o):n)||(t.exports=i)}],o.c=n,o.d=function(t,r,e){o.o(t,r)||Object.defineProperty(t,r,{enumerable:!0,get:e})},o.r=function(t){"undefined"!=typeof Symbol&&Symbol.toStringTag&&Object.defineProperty(t,Symbol.toStringTag,{value:"Module"}),Object.defineProperty(t,"__esModule",{value:!0})},o.t=function(r,t){if(1&t&&(r=o(r)),8&t)return r;if(4&t&&"object"==typeof r&&r&&r.__esModule)return r;var e=Object.create(null);if(o.r(e),Object.defineProperty(e,"default",{enumerable:!0,value:r}),2&t&&"string"!=typeof r)for(var n in r)o.d(e,n,function(t){return r[t]}.bind(null,n));return e},o.n=function(t){var r=t&&t.__esModule?function(){return t.default}:function(){return t};return o.d(r,"a",r),r},o.o=function(t,r){return Object.prototype.hasOwnProperty.call(t,r)},o.p="",o(o.s=0);function o(t){if(n[t])return n[t].exports;var r=n[t]={i:t,l:!1,exports:{}};return e[t].call(r.exports,r,r.exports,o),r.l=!0,r.exports}var e,n});
/*!
 * jQuery PathBrowser
 *
 * (c) 2012 SABnzbd Team, Inc. All rights reserved.
 *
 * Dual licensed under MIT or GPLv2 licenses
 *   http://en.wikipedia.org/wiki/MIT_License
 *   http://en.wikipedia.org/wiki/GNU_General_Public_License
 *
 * Changed by Safihre - 11 Nov 2015
*/
;(function($) {
    // Building object
    function FileBrowser(element) {
        // Initialize
        this.element = $(element);
        this.initialDir = null;
        this.showFiles = false;
        this.currentBrowserPath = null;
        this.currentRequest = null;
        this.fileBrowserDialog = $('#filebrowser_modal .modal-body');
        this.fileBrowserTitle = this.element.data('title') || $('label[for="'+this.element.attr('id')+'"]').text() || '';

        // Start
        this.init()
    };

    // Adding button
    FileBrowser.prototype.init = function () {
        // Self-reference
        var self = this;

        // Small or big button
        buttonText = this.element.hasClass('fileBrowserSmall') ? '' : configTranslate.browseText;

        // Add button
        this.element.addClass('fileBrowserField').after(
            $('<button class="btn btn-default fileBrowser" type="button"><span class="glyphicon glyphicon-folder-open"></span> '+buttonText+'</button>').click(function () {
                self.openBrowser();
            })
        )
    }

    // Open browser-window
    FileBrowser.prototype.openBrowser = function() {
        // Self-reference
        var self = this;

        // set up the browser and launch the dialog
        // textbox (not saved) path > textbox (saved) path > none
        this.initialDir = this.element.val() || this.element.data('initialdir') ||  '';

        // If there's no seperator, it must be a relative path
        if(this.initialDir.split(folderSeperator).length < 2 && this.element.data('initialdir')) {
            this.initialDir = this.element.data('initialdir') + folderSeperator + this.element.val();
        }

        // Are we selecting files or folders
        if(this.element.data('files')) {
            this.showFiles = true
        }

        // Browse
        this.browse(this.initialDir , folderBrowseUrl);

        // Choose path and close modal
        $('#filebrowser_modal_accept').click(function() {
            // Is it a relative path?
            if(self.currentBrowserPath.indexOf(self.element.data('initialdir')) === 0) {
                // Remove start
                self.currentBrowserPath = self.currentBrowserPath.replace(self.element.data('initialdir')+folderSeperator, '');
                // If it's identical to the initial dir the replacement won't work
                if(self.currentBrowserPath === self.element.data('initialdir')) {
                    self.currentBrowserPath = '';
                }
            }

            // Changed?
            if(self.element.val() !== self.currentBrowserPath) {
                self.element.val(self.currentBrowserPath);
                formHasChanged = true;
            }

            // Hide and stop default action
            $('#filebrowser_modal').modal('hide');
            return false;
        })

        // Show hidden folders
        $('#show_hidden_folders').off('change')
        $('#show_hidden_folders').on('change', function() {
            self.browse(self.currentBrowserPath , folderBrowseUrl);
        })

        // Use custom title instead of default and open modal
        $('#filebrowser_modal .modal-header h4').text(this.fileBrowserTitle);
        $('#filebrowser_modal').modal('show');
        return false;
    }

    FileBrowser.prototype.browse = function(path, endpoint) {
        // Self-reference
        var self = this;

        // Still loading
        if (this.currentRequest) this.currentRequest.abort();

        // Show hidden folders
        var params = { name: path}
        if($('#show_hidden_folders').is(':checked')) {
            params['show_hidden_folders'] = "1"
        }

        // Show files?
        if(this.showFiles) {
            params['show_files'] = "1"
        }

        // Get current folders
        this.currentBrowserPath = path;
        this.currentRequest = $.getJSON(endpoint, params, function (data) {
            // Clean
            self.fileBrowserDialog.empty();

            // Make list
            var list = $('<div class="list-group">').appendTo(self.fileBrowserDialog);
            $.each(data.paths, function (i, entry) {
                // Title for first one
                if(i === 0) {
                    self.fileBrowserDialog.prepend($('<h4>').text(entry.current_path))
                    return
                }
                // Regular link
                link = $('<a class="list-group-item" href="javascript:void(0)" />').click(function () {
                    // Are we looking for files and did we select a file?
                    if(self.showFiles && !entry.dir) {
                        // Trigger selection
                        self.currentBrowserPath = entry.path
                        $('#filebrowser_modal_accept').click()
                    } else {
                        self.browse(entry.path, endpoint);
                    }
                }).text(entry.name);

                // Back image
                if(entry.name === '..') {
                    $('<span class="glyphicon glyphicon-arrow-left"></span> ').prependTo(link);
                } else if(!entry.dir) {
                    $('<span class="glyphicon glyphicon-file"></span> ').prependTo(link);
                } else {
                    $('<span class="glyphicon glyphicon-folder-open"></span> ').prependTo(link);
                }
                // Add to list
                link.appendTo(list);
            });

        });
    }

    // Make sure we have unique instances
    $.fn.fileBrowser = function () {
        return this.each(function () {
            if (!$.data(this, 'plugin_FileBrowser')) {
                $.data(this, 'plugin_FileBrowser', new FileBrowser(this));
            }
        });
    }
})(jQuery);

/*
 * Takes the inputs-elements found in the current selector
 * and extracts the values into the provided data-object.
 */
$.fn.extractFormDataTo = function(target) {
    var inputs = $("input[type != 'submit'][type != 'button']", this);

    // could use .serializeArray() but that omits unchecked items
    inputs.each(function (i,elem) {
        target[elem.name] = elem.value;
    });

    var selects = $("select", this);

    selects.each(function (i,elem) {
        if (elem.selectedOptions.length > 1) {
            // Handle <select multiple="multiple">
            target[elem.name] = Array.from(elem.selectedOptions).map(({ value }) => value).toString();
        } else {
            target[elem.name] = elem.value;
        }
    });

    return this;
}

/*!
 * Config JS
 *
 * (c) 2015 SABnzbd Team, Inc. All rights reserved.
 */

$.ajaxSetup({
    headers: { "X-SABnzbd-CSRF": csrfToken }
});

function config_success() {
    $('.saveButton[disabled=disabled]').each(function () {
        $(this).removeAttr("disabled").html('<span class="glyphicon glyphicon-ok"></span> '+configTranslate.saveChanges);
    });
    // Let us leave!
    formWasSubmitted = true;
    formHasChanged = false;
}
function config_failure() {
    $('.saveButton[disabled=disabled]').each(function () {
        $(this).removeAttr("disabled").addClass('btn-danger').html('<span class="glyphicon glyphicon-remove"></span> '+configTranslate.failed);
    });
    // Can't go yet..
    formWasSubmitted = false;
}

function loadFavicons() {
    $('.favicon').each(function(i, container) {
        // No referrer, some sites block hotlinking from other origins
        var faviconImage = new Image()
        faviconImage.referrerPolicy = 'no-referrer'
        faviconImage.onload = function() {
            $(container).append(faviconImage)
        }
        faviconImage.onerror = function() {
            $(container).append('<span class="glyphicon glyphicon-list"></span>')
        }
        faviconImage.src = '//' + $(container).data('domain') + '/favicon.ico'
    })
}
function do_restart() {
    // Show overlay
    $('.main-restarting').show()

    // Check if we need redirect
    // Uses == on purpose, because val() returns string and data() returns int!
    var switchedHTTPS = ($('#enable_https').is(':checked') === ($('#enable_https').data('original') === undefined))
    var portsUnchanged  = ($('#port').val() == $('#port').data('original')) && ($('#https_port').val() == $('#https_port').data('original'))

    // Are we on settings page or did nothing change?
    if(!$('body').hasClass('General') || (!switchedHTTPS && portsUnchanged)) {
        // Same as before
        var urlTotal = window.location.origin + urlBase
    } else {
        // Protocol and port depend on http(s) setting
        if($('#enable_https').is(':checked') && (window.location.protocol === 'https:' || !$('#https_port').val())) {
            // Https on and we visited this page from HTTPS
            var urlProtocol = 'https:';
            var urlPort = $('#https_port').val() ? $('#https_port').val() : $('#port').val();
        } else {
            // Regular
            var urlProtocol = 'http:';
            var urlPort = $('#port').val();
        }

        // We cannot make a good guess for the IP, so at least we assume that stays the same
        var urlTotal = urlProtocol + '//' + window.location.hostname + ':' + urlPort + urlBase;
    }

    // Show where we are going to connect
    $('.main-restarting .restarting-url').text(urlTotal)

    // Initiate restart
    $.ajax({ url: rootURL + 'api?mode=restart', type: 'POST',
        complete: function() {
            // Keep counter of failures
            var loopCounter = 0;

            // Now we try until we can connect
            setInterval(function() {
                loopCounter = loopCounter+1;
                // We skip the first one so we give it time to shutdown
                if(loopCounter < 2) {
                    return
                }
                $.ajax({ url: urlTotal,
                    success: function() {
                        // Back to base
                        location.href = urlTotal;
                    },
                    error: function(status, text) {
                        // Too many failures and we give up
                        if(loopCounter >= 10) {
                            // If the port has changed 'Access-Control-Allow-Origin' header will not allow
                            // us to check if the server is back up. So after 10 failures (20 sec) we redirect
                            // anyway in the hopes it works anyway..
                            location.href = urlTotal;
                        }
                    }
                })
            }, 2000)

            // Exception if we go from HTTPS to HTTP
            // (this is not allowed by browsers and all of the above will be ignored)
            if(window.location.protocol !== urlProtocol) {
                // Saftey redirect after 20 sec
                setTimeout(function() {
                    location.href = urlTotal;
                }, 20*1000)
            }
        }
    });
}
// New credentials take effect at once, so this session no longer has access
function go_to_login() {
    // Let us leave without the unsaved-changes prompt
    formWasSubmitted = true;
    formHasChanged = false;
    location.href = rootURL + 'login';
}

// Remove obfuscation
function removeObfuscation() {
    $('input[data-hide]').each(function(index, objInput) {
        $(objInput).attr('name', $(objInput).data('hide'))
    })
    return true
}

// Set default functions for the autocomplete everywhere
jQuery.extend(jQuery.fn.typeahead.defaults, {
    source: function (query, process) {
        // If there's no separator, it must be a relative path
        if(query.split(folderSeperator).length < 2 && this.$element.data('initialdir')) {
            query  = this.$element.data('initialdir') + folderSeperator + query;
        }
        var params = { compact: "1", name: query }
        if($('#show_hidden_folders').is(':checked')) {
            params['show_hidden_folders'] = "1"
        }
        if(this.$element.data('files')) {
            params['show_files'] = "1"
        }
        // Get info from the API
        return jQuery.get(folderBrowseUrl, params, function (data) {
            return process(data["paths"]);
        });
    },
    updater: function(item) {
        // Is it a relative path?
        if(item.indexOf(this.$element.data('initialdir')) === 0) {
            // Remove start
            return item.replace(this.$element.data('initialdir') + folderSeperator, '');
        }
        // Full path
        return item
    }
})

$(document).ready(function () {
    $('form').append('<input type="hidden" name="csrf_token" value="' + csrfToken + '">');

    /**
        Restart function
    **/
    $('.sabnzbd_restart').click(function () {
        $('.sabnzbd_restart').each(function () {
            $(this).attr("disabled", "disabled");
        });
        if (confirm(configTranslate.explainRestart.replace(/\<br(\s*\/|)\>/g, '\n'))) {
            $(this).attr("value", configTranslate.wizzardRestart);
            // Let us leave!
            formWasSubmitted = true;
            do_restart();
        }
        $('.sabnzbd_restart').each(function () {
            $(this).removeAttr("disabled");
        });
        return false;
    });

    /**
        Submit the form
    **/
    $('.fullform').ajaxForm({
        // But first remove Obfuscation!
        beforeSerialize: removeObfuscation,
        beforeSubmit: function (arr, form, options) {
            // Only in the current form
            form.find('.saveButton').each(function () {
                $(this).attr("disabled", "disabled").removeClass('btn-danger').html('<span class="glyphicon glyphicon-transfer"></span> ' + configTranslate.saving);
            });
        },
        success: function (json, statusText, xhr, form) {
            if (json.error) {
               $('#config_err_msg').text(json.error);
               alert(json.error)
               config_failure()
            } else if(json.value && json.value.restart_req) {
                // Trigger restart question
                if(confirm(configTranslate.needRestart + "\n" + configTranslate.buttonRestart + " SABnzbd?")) {
                    // No more questions
                    do_restart();
                } else if(json.value.login_req) {
                    go_to_login();
                } else {
                    $('#config_err_msg').text(" ");
                    setTimeout(config_success, 1000);
                }
            } else if(json.value && json.value.login_req) {
                go_to_login();
            } else if(form && form.is('[data-reload-on-save]')) {
                // Values changed that are rendered by the server, so reload the page
                $('#config_err_msg').text(" ");
                formWasSubmitted = true;
                formHasChanged = false;
                location.reload();
            } else {
               $('#config_err_msg').text(" ");
               setTimeout(config_success, 1000);
            }
        },
        error: function () {
            config_failure()
        },
        timeout: 3000
    });

    /**
        Form changes tracking
    **/
    $(document).on("submit", "form", function(event){
        // Let us leave!
        formWasSubmitted = true;
        formHasChanged = false;
    });
    $('#content').on('change', 'form input[type!="submit"][type!="button"], form select, form textarea', function (e) {
        formHasChanged = true;
        formWasSubmitted = false;
    });
    window.onbeforeunload = function (e) {
        if (formHasChanged && !formWasSubmitted) {
            var message = configTranslate.confirmLeave, e = e || window.event;
            if (e) {
                e.returnValue = message;
            }
            return message;
        }
    }

    // Fix for touch devices needing double click on the menu
    $('.navbar-nav li a').on('touchstart', function(e) {
        $(this).click()
    })

    // Add hover to checkboxes (can't do it with CSS)
    $('input[type="checkbox"]').siblings('label').addClass('config-hover')
    $('input[type="checkbox"]').parents('label').addClass('config-hover')

    // Disable sections
    var checkDisabled = '#enable_tv_sorting, #enable_movie_sorting, #enable_date_sorting'

    $(checkDisabled).on('change', function() {
        $(this).parent().nextAll().toggleClass('disabled')
    }).each(function() {
        if(!$(this).is(':checked')) {
            $(this).parent().nextAll().addClass('disabled')
        }
    })

    // Advanced or not?
    $('.advanced-button').on('change', function(event){
        localStorage.setItem('advanced-settings', !$('.advanced-settings').is(':visible'))
        $('.advanced-settings').toggle()
    })
    if(localStorage.getItem('advanced-settings') === 'true') {
        $('.advanced-settings').show()
        $('#advanced-settings-button').prop('checked', true)
    }

    // Add tooltips
    // Render tooltips in the body, otherwise they get clipped by sections with overflow: hidden
    jQuery.fn.tooltip.Constructor.DEFAULTS.container = 'body'
    jQuery('[title]').tooltip()
});

/*
* SEARCH FUNCTIONALITY
*/
// Make :contains() case-insensitive
$.expr[":"].contains = $.expr.createPseudo(function(arg) {
    return function( elem ) {
        return $(elem).text().toUpperCase().indexOf(arg.toUpperCase()) >= 0;
    };
});

// Create list of pages to check and empty contain for results
var arrPages = ['general', 'folders', 'switches', 'sorting', 'notify', 'special']
var pagesContainer = new Array(arrPages.length);

// Add trigger to focus on the field and load the results
$(document).ready(function() {
    $('#search-menu').on('shown.bs.dropdown', function(event) {
        setConfigSearchExpanded(true)
        // Focus so easy typing
        $('#search-box').focus()
        // Load things to search if we haven't yet
        if(!pagesContainer[0]) {
            $.each(arrPages, function(index, page) {
                $.get(rootURL + 'config/' + page, function(data) {
                    pagesContainer[index] = $(data).find('label')
                });
            });
        }
    }).on('hidden.bs.dropdown', function(event) {
        setConfigSearchExpanded(false)
    });

    $('#search-box').on('keydown', function(event) {
        var key = event.key || event.which;
        var isArrowDown = key === 'ArrowDown' || key === 40;
        var isArrowUp = key === 'ArrowUp' || key === 38;
        var isEscape = key === 'Escape' || key === 'Esc' || key === 27;

        if(isArrowDown || isArrowUp) {
            event.preventDefault();
            event.stopPropagation();
            focusConfigSearchResult(isArrowDown ? 1 : -1)
        } else if(isEscape) {
            event.preventDefault();
            event.stopPropagation();
            closeConfigSearch()
        }
    });

    $('#search-dropdown').on('keydown', 'a.config-search-result', function(event) {
        var key = event.key || event.which;
        var isArrowDown = key === 'ArrowDown' || key === 40;
        var isArrowUp = key === 'ArrowUp' || key === 38;
        var isEscape = key === 'Escape' || key === 'Esc' || key === 27;

        if(isArrowDown || isArrowUp) {
            event.preventDefault();
            event.stopPropagation();
            focusConfigSearchResult(isArrowDown ? 1 : -1)
        } else if(isEscape) {
            event.preventDefault();
            event.stopPropagation();
            closeConfigSearch()
        }
    }).on('mouseenter focus', 'a.config-search-result', function() {
        getConfigSearchResults().parent().removeClass('active')
        $(this).parent().addClass('active')
    });

    // For the scrolling
    // *only* if we have anchor on the url
    if(window.location.hash) {
        // Sometimes the ID is non-existing
        try {
            // Could be an Advanced setting
            if(!$(window.location.hash).is(':visible')) {
                // Show advanced settings, but don't save in localStorage
                $('.advanced-settings').toggle()
            }
            // smooth scroll to the anchor id
            $('html, body').animate({
                scrollTop: $(window.location.hash).offset().top -100 + 'px'
            }, 750, 'swing');
            setTimeout(function() {
                $(window.location.hash).focus()
            }, 750)
        } catch(err) {}
    }
})

// Don't go too fast
var searchTimeout

function getConfigSearchResults() {
    return $('#search-dropdown').find('a.config-search-result')
}

function setConfigSearchExpanded(expanded) {
    $('#search-menu > a[data-toggle="dropdown"]').attr('aria-expanded', expanded ? 'true' : 'false')
}

function closeConfigSearch() {
    $('#search-menu').removeClass('open')
    setConfigSearchExpanded(false)
    $('#search-box').focus()
}

function focusConfigSearchResult(offset) {
    var $results = getConfigSearchResults()
    var activeIndex = $results.index(document.activeElement)
    var nextIndex

    if(!$results.length) return

    if(activeIndex < 0) {
        nextIndex = offset > 0 ? 0 : $results.length - 1
    } else {
        nextIndex = activeIndex + offset
        if(nextIndex >= $results.length) nextIndex = 0
        if(nextIndex < 0) nextIndex = $results.length - 1
    }

    getConfigSearchResults().parent().removeClass('active')
    $results.eq(nextIndex).parent().addClass('active')
    $results.eq(nextIndex).focus()
}

function doConfigSearch(value) {
    // Cancel previous
    clearTimeout(searchTimeout)
    // Build new search
    var searchTerm = $.trim($(value).val())
    var searchOutput = $('#search-dropdown')

    // Build new search
    searchTimeout = setTimeout(function() {
        // Clear the output
        searchOutput.find('li:not(:first)').remove()
        // Anything to search for?
        if (searchTerm.length < 2) return
        // Find some results!
        $.each(pagesContainer, function(page_index, results) {
            if(!results) return
            // Get the matches
            var subResults = results.filter(function() {
                return $(this).text().toUpperCase().indexOf(searchTerm.toUpperCase()) >= 0
            })
            if(subResults.length > 0) {
                // Add the section
                searchOutput.append($('<li class="divider"></li>'))
                searchOutput.append($('<li class="dropdown-header"></li>').text(configTranslate.searchPages[page_index]))
                $.each(subResults, function(index, result) {
                    var resultUrl = rootURL + 'config/' + arrPages[page_index] +  '#' + $(result).attr('for')
                    searchOutput.append(
                        $('<li></li>').append(
                            $('<a class="config-search-result"></a>')
                                .attr('href', resultUrl)
                                .text($(result).text())
                        )
                    )
                })
            }
        })
    }, 200)
}
